import json
from unittest import IsolatedAsyncioTestCase, TestCase

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from app.agent.context_budget import (
    ContextBudget,
    ContextOverflow,
    invoke_model,
    protected_tables,
)
from app.conf.app_config import ModelBudget


class ContextBudgetTests(TestCase):
    def test_optional_items_are_removed_before_required_conditions(self):
        budget = ContextBudget({"intent": ModelBudget(180, 250, 50)})
        mandatory = {
            "question": "只看圣保罗",
            "context": {"metrics": ["gmv"], "customer_states": ["SP"]},
        }
        packed = budget.pack(
            "intent",
            "系统规则",
            mandatory,
            {"recent": ["简短描述", "无关历史" * 1000]},
        )
        actual = json.loads(packed.messages[1].content)
        self.assertEqual(actual["question"], mandatory["question"])
        self.assertEqual(actual["context"], mandatory["context"])
        self.assertEqual(actual["recent"], ["简短描述"])
        self.assertGreater(packed.estimated_before, packed.estimated_after)
        self.assertIn("recent", packed.dropped)

    def test_required_overflow_is_rejected(self):
        budget = ContextBudget({"intent": ModelBudget(100, 160, 50)})
        with self.assertRaises(ContextOverflow):
            budget.pack("intent", "规则", {"question": "不可截断" * 1000})

    def test_keeps_metric_dependencies_and_join_keys(self):
        candidates = [
            {"name": "orders", "columns": [
                {"name": "order_id", "role": "primary_key"},
                {"name": "order_status", "role": "dimension"},
            ]},
            {"name": "order_items", "columns": [
                {"name": "order_id", "role": "foreign_key"},
                {"name": "price", "role": "measure"},
                {"name": "freight_value", "role": "measure"},
            ]},
        ]
        metrics = [{"name": "merchandise_amount", "relevant_columns": ["order_items.price"]}]
        selected = protected_tables(candidates, metrics, {"orders": ["order_status"]})
        self.assertEqual(
            {table["name"]: [c["name"] for c in table["columns"]] for table in selected},
            {"orders": ["order_id", "order_status"], "order_items": ["order_id", "price"]},
        )
        self.assertEqual(len(candidates[1]["columns"]), 3)


class ContextInvocationTests(IsolatedAsyncioTestCase):
    async def test_invoke_returns_underlying_message(self):
        message = AIMessage(content='{"intent":"chat"}')
        packed = ContextBudget().pack("chat", "系统规则", {"question": "你好"})
        response = await invoke_model("chat", RunnableLambda(lambda _: message), packed.messages)
        self.assertEqual(response.content, '{"intent":"chat"}')
