import asyncio
from unittest import IsolatedAsyncioTestCase

from pydantic import BaseModel, ConfigDict

from app.tools.executor import ToolExecutionError, ToolExecutor
from app.tools.registry import ToolRegistry
from app.tools.schemas import ToolContext, ToolPlan, ToolStep


class Value(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


class ToolExecutorTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.registry = ToolRegistry()
        self.calls = []

        async def double(context, arguments):
            self.calls.append(arguments.value)
            return {"value": arguments.value * 2}

        self.registry.register(
            "double", "Double", Value, Value, double, warehouse_calls=1
        )
        self.executor = ToolExecutor(
            self.registry, ToolContext(), max_calls=3, max_warehouse_calls=2
        )

    async def test_typed_plan_resolves_references_in_order(self):
        plan = ToolPlan(
            steps=[
                ToolStep(
                    id="second",
                    tool="double",
                    arguments={"value": {"$ref": "first.value"}},
                    depends_on=["first"],
                ),
                ToolStep(id="first", tool="double", arguments={"value": 3}),
            ]
        )
        results = await self.executor.execute_plan(plan)
        self.assertEqual(results["second"].value, 12)
        self.assertEqual(self.calls, [3, 6])
        self.assertEqual(len(self.executor.trace), 2)
        self.assertNotIn("arguments", self.executor.trace[0])

    async def test_unknown_reference_is_rejected_before_any_handler(self):
        plan = ToolPlan(
            steps=[
                ToolStep(id="first", tool="double", arguments={"value": 1}),
                ToolStep(
                    id="second",
                    tool="double",
                    arguments={"value": {"$ref": "first.nonexistent"}},
                    depends_on=["first"],
                ),
            ]
        )
        with self.assertRaises(ToolExecutionError):
            await self.executor.execute_plan(plan)
        self.assertEqual(self.calls, [])

    async def test_cycle_is_rejected_before_any_handler(self):
        plan = ToolPlan(
            steps=[
                ToolStep(
                    id="first",
                    tool="double",
                    arguments={"value": 1},
                    depends_on=["second"],
                ),
                ToolStep(
                    id="second",
                    tool="double",
                    arguments={"value": 2},
                    depends_on=["first"],
                ),
            ]
        )
        with self.assertRaises(ToolExecutionError):
            await self.executor.execute_plan(plan)
        self.assertEqual(self.calls, [])

    async def test_plan_budget_is_checked_before_any_handler(self):
        plan = ToolPlan(
            steps=[
                ToolStep(id=f"step{i}", tool="double", arguments={"value": i})
                for i in range(3)
            ]
        )
        with self.assertRaises(ToolExecutionError):
            await self.executor.execute_plan(plan)
        self.assertEqual(self.calls, [])

    async def test_unknown_and_invalid_direct_tool_cannot_execute(self):
        for name, arguments in (
            ("unknown", {"value": 1}),
            ("double", {"value": "invalid"}),
        ):
            with self.assertRaises(ToolExecutionError):
                await self.executor.execute(name, arguments)
        self.assertEqual(self.calls, [])

    async def test_output_validation_and_budget_count_failed_call(self):
        async def bad(context, arguments):
            return {"unexpected": 1}

        self.registry.register("bad", "Bad", Value, Value, bad, warehouse_calls=2)
        with self.assertRaises(ToolExecutionError):
            await self.executor.execute("bad", {"value": 1})
        with self.assertRaises(ToolExecutionError):
            await self.executor.execute("double", {"value": 1})
        self.assertEqual(self.calls, [])

    async def test_timeout_cancels_handler(self):
        async def slow(context, arguments):
            await asyncio.sleep(1)
            self.calls.append(1)
            return {"value": 1}

        self.registry.register("slow", "Slow", Value, Value, slow, timeout=0.01)
        with self.assertRaises(ToolExecutionError) as caught:
            await self.executor.execute("slow", {"value": 1})
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(self.calls, [])

    async def test_original_handler_error_is_chained(self):
        async def fail(context, arguments):
            raise RuntimeError("specific")

        self.registry.register("fail", "Fail", Value, Value, fail)
        with self.assertRaises(ToolExecutionError) as caught:
            await self.executor.execute("fail", {"value": 1})
        self.assertIsInstance(caught.exception.__cause__, RuntimeError)
