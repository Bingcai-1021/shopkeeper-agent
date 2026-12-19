"""Validate dependencies and resolve reference values without evaluating code."""

import re
from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel, ValidationError

from app.tools.registry import ToolRegistry
from app.tools.schemas import ToolExecutionError, ToolPlan, ToolStep

_REFERENCE = re.compile(
    r"^([A-Za-z][A-Za-z0-9_-]*)\.([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)$"
)


def _reference(value: dict) -> tuple[str, list[str]]:
    reference = value.get("$ref")
    matched = _REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
    if len(value) != 1 or not matched:
        raise ToolExecutionError("invalid_reference", "无效的工具结果引用")
    return matched[1], matched[2].split(".")


def references(value: Any) -> Iterator[tuple[str, list[str]]]:
    if isinstance(value, dict):
        if "$ref" in value:
            yield _reference(value)
        else:
            for item in value.values():
                yield from references(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from references(item)


def _valid_output_path(schema: dict, path: list[str], root: dict) -> bool:
    if not path:
        return True
    if "$ref" in schema:
        target = schema["$ref"].removeprefix("#/$defs/")
        return _valid_output_path(root.get("$defs", {}).get(target, {}), path, root)
    if "anyOf" in schema:
        return any(_valid_output_path(item, path, root) for item in schema["anyOf"])
    if "oneOf" in schema:
        return any(_valid_output_path(item, path, root) for item in schema["oneOf"])
    key, *remaining = path
    if key in schema.get("properties", {}):
        return _valid_output_path(schema["properties"][key], remaining, root)
    if schema.get("type") == "array":
        return key.isdigit() and _valid_output_path(
            schema.get("items", {}), remaining, root
        )
    if schema.get("type") == "object":
        additional = schema.get(
            "additionalProperties", not bool(schema.get("properties"))
        )
        return additional is True or (
            isinstance(additional, dict)
            and _valid_output_path(additional, remaining, root)
        )
    # Any-valued fields may only be checked after their producing tool runs.
    return not schema.get("type") and not schema.get("properties")


def validate_plan(plan: ToolPlan, registry: ToolRegistry) -> list[ToolStep]:
    steps = {step.id: step for step in plan.steps}
    if len(steps) != len(plan.steps):
        raise ToolExecutionError("invalid_plan", "工具计划包含重复步骤")

    for step in plan.steps:
        if step.tool not in registry:
            raise ToolExecutionError("unknown_tool", f"未注册的工具 {step.tool}")
        dependencies = set(step.depends_on)
        if not dependencies <= steps.keys():
            raise ToolExecutionError("invalid_plan", "工具计划依赖不存在的步骤")
        refs = list(references(step.arguments))
        for source, path in refs:
            if source not in dependencies:
                raise ToolExecutionError(
                    "invalid_reference", "工具结果引用必须具有明确依赖"
                )
            source_tool = steps[source].tool
            if source_tool not in registry:
                raise ToolExecutionError("unknown_tool", f"未注册的工具 {source_tool}")
            schema = registry.get(source_tool).output_model.model_json_schema(
                by_alias=False, mode="serialization"
            )
            if not _valid_output_path(schema, path, schema):
                raise ToolExecutionError(
                    "invalid_reference", "引用的工具结果字段不存在"
                )
        if not refs:
            try:
                registry.get(step.tool).input_model.model_validate(
                    step.arguments, extra="forbid"
                )
            except ValidationError as error:
                raise ToolExecutionError(
                    "invalid_input", f"工具 {step.tool} 参数校验失败"
                ) from error

    ordered: list[ToolStep] = []
    completed: set[str] = set()
    while len(ordered) < len(steps):
        available = [
            step
            for step in plan.steps
            if step.id not in completed and set(step.depends_on) <= completed
        ]
        if not available:
            raise ToolExecutionError("invalid_plan", "工具计划存在循环依赖")
        for step in available:
            ordered.append(step)
            completed.add(step.id)
    return ordered


def resolve_references(value: Any, results: dict[str, BaseModel]) -> Any:
    if isinstance(value, dict):
        if "$ref" not in value:
            return {
                key: resolve_references(item, results) for key, item in value.items()
            }
        source, path = _reference(value)
        if source not in results:
            raise ToolExecutionError("invalid_reference", "被引用的工具结果尚不可用")
        current = results[source].model_dump(mode="python")
        for key in path:
            if isinstance(current, dict) and key in current:
                current = current[key]
            elif (
                isinstance(current, (list, tuple))
                and key.isdigit()
                and int(key) < len(current)
            ):
                current = current[int(key)]
            else:
                raise ToolExecutionError(
                    "invalid_reference", "工具实际结果缺少引用字段"
                )
        return current
    if isinstance(value, (list, tuple)):
        return [resolve_references(item, results) for item in value]
    return value
