"""Server-controlled allowlist of callable, schema-validated tools."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from math import isfinite
from typing import Any

from pydantic import BaseModel, TypeAdapter

from app.tools.schemas import ToolContext, ToolName

ToolHandler = Callable[[ToolContext, BaseModel], Awaitable[BaseModel | dict]]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: ToolHandler
    timeout: float
    warehouse_calls: int


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}

    def register(
        self,
        name: str,
        description: str,
        input_model: type[BaseModel],
        output_model: type[BaseModel],
        handler: ToolHandler,
        *,
        timeout: float = 60,
        warehouse_calls: int = 0,
    ) -> None:
        TypeAdapter(ToolName).validate_python(name)
        if name in self._tools:
            raise ValueError(f"Tool {name} is already registered")
        if (
            not callable(handler)
            or not issubclass(input_model, BaseModel)
            or not issubclass(output_model, BaseModel)
            or not isfinite(timeout)
            or timeout <= 0
            or not isinstance(warehouse_calls, int)
            or warehouse_calls < 0
        ):
            raise ValueError(f"Invalid tool declaration: {name}")
        self._tools[name] = ToolDefinition(
            name,
            description,
            input_model,
            output_model,
            handler,
            timeout,
            warehouse_calls,
        )

    def get(self, name: str) -> ToolDefinition:
        return self._tools[name]

    def catalog(self) -> list[dict[str, Any]]:
        """Only declarative metadata is exposed to the model."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_model.model_json_schema(),
                "output_schema": tool.output_model.model_json_schema(),
                "warehouse_calls": tool.warehouse_calls,
            }
            for tool in self._tools.values()
        ]

    def __contains__(self, name: str) -> bool:
        return name in self._tools
