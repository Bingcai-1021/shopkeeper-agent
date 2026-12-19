"""Execute only registered tools under a per-turn deadline and call budgets."""

import asyncio
from math import isfinite
from time import perf_counter
from typing import Any

from pydantic import BaseModel, ValidationError

from app.tools.planning import references, resolve_references, validate_plan
from app.tools.registry import ToolRegistry
from app.tools.schemas import ToolContext, ToolExecutionError, ToolPlan


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        context: ToolContext,
        max_calls: int = 8,
        max_warehouse_calls: int = 4,
        timeout: float = 90,
    ):
        if (
            max_calls < 1
            or max_warehouse_calls < 0
            or not isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Invalid tool execution limits")
        self.registry = registry
        self.context = context
        self.max_calls = max_calls
        self.max_warehouse_calls = max_warehouse_calls
        self.deadline = perf_counter() + timeout
        self.calls = 0
        self.warehouse_calls = 0
        self.trace: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    def _check_budget(self, calls: int, warehouse_calls: int) -> None:
        if self.calls + calls > self.max_calls:
            raise ToolExecutionError("budget_exceeded", "工具调用次数已达到上限")
        if self.warehouse_calls + warehouse_calls > self.max_warehouse_calls:
            raise ToolExecutionError("budget_exceeded", "数仓查询次数已达到上限")
        if perf_counter() >= self.deadline:
            raise ToolExecutionError("timeout", "工具执行时间已达到上限")

    async def _execute(self, name: str, arguments: dict | BaseModel) -> BaseModel:
        started = perf_counter()
        status = "error"
        error_code = None
        cost = 0
        try:
            if name not in self.registry:
                raise ToolExecutionError("unknown_tool", f"未注册的工具 {name}")
            tool = self.registry.get(name)
            values = (
                arguments.model_dump(mode="python")
                if isinstance(arguments, BaseModel)
                else arguments
            )
            if list(references(values)):
                raise ToolExecutionError(
                    "invalid_reference", "直接工具调用必须提供实际参数"
                )
            try:
                typed_input = tool.input_model.model_validate(values, extra="forbid")
            except ValidationError as error:
                raise ToolExecutionError(
                    "invalid_input", "工具输入参数校验失败"
                ) from error
            self._check_budget(1, tool.warehouse_calls)
            self.calls += 1
            self.warehouse_calls += tool.warehouse_calls
            cost = tool.warehouse_calls
            try:
                async with asyncio.timeout(
                    min(tool.timeout, self.deadline - perf_counter())
                ):
                    output = await tool.handler(self.context, typed_input)
            except TimeoutError as error:
                raise ToolExecutionError("timeout", "工具执行超时") from error
            except ToolExecutionError:
                raise
            except Exception as error:
                raise ToolExecutionError("handler_error", "工具执行失败") from error
            if isinstance(output, BaseModel):
                output = output.model_dump(mode="python")
            try:
                result = tool.output_model.model_validate(output, extra="forbid")
            except ValidationError as error:
                raise ToolExecutionError(
                    "invalid_output", "工具结果校验失败"
                ) from error
            status = "ok"
            return result
        except ToolExecutionError as error:
            error_code = error.code
            raise
        except asyncio.CancelledError:
            status = "interrupted"
            error_code = "cancelled"
            raise
        finally:
            self.trace.append(
                {
                    "tool": name if name in self.registry else "[unknown]",
                    "status": status,
                    "error_code": error_code,
                    "duration_ms": round((perf_counter() - started) * 1000),
                    "warehouse_calls": cost,
                }
            )

    async def execute(self, name: str, arguments: dict | BaseModel) -> BaseModel:
        # The same session must not serve concurrent calls from this executor.
        async with self._lock:
            return await self._execute(name, arguments)

    async def execute_plan(self, plan: ToolPlan) -> dict[str, BaseModel]:
        async with self._lock:
            ordered = validate_plan(plan, self.registry)
            self._check_budget(
                len(ordered),
                sum(self.registry.get(step.tool).warehouse_calls for step in ordered),
            )
            results: dict[str, BaseModel] = {}
            for step in ordered:
                arguments = resolve_references(step.arguments, results)
                results[step.id] = await self._execute(step.tool, arguments)
            return results
