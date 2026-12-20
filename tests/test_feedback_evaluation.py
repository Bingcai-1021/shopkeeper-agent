from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

from app.agent.sql_cases import assert_case_fixture_isolation


class EvaluationComparisonTests(TestCase):
    def test_per_case_regression_and_metric_delta(self):
        from tests.evaluations.compare_runs import compare

        baseline = {
            "manifest": {
                "run_id": "old",
                "model": "model-a",
                "fixture_sha256": "fixture-a",
            },
            "summary": {
                "mean_ms": 100,
                "accuracy": {"intent": {"passed": 2, "tested": 2}},
                "metrics": {"self_repair_success": {"passed": 1, "tested": 1}},
            },
            "turns": [
                {"group": "1", "repetition": 1, "turn": 1, "classification": "PASS",
                 "checks": {"intent": True}, "errors": []},
                {"group": "1", "repetition": 1, "turn": 2, "classification": "FAIL",
                 "checks": {"context": False}, "errors": ["wrong context"]},
            ],
        }
        candidate = {
            "manifest": {
                "run_id": "new",
                "model": "model-b",
                "fixture_sha256": "fixture-a",
            },
            "summary": {
                "mean_ms": 120,
                "accuracy": {"intent": {"passed": 2, "tested": 2}},
                "metrics": {"self_repair_success": {"passed": 1, "tested": 2}},
            },
            "turns": [
                {"group": "1", "repetition": 1, "turn": 1, "classification": "FAIL",
                 "checks": {"intent": False}, "errors": ["wrong intent"]},
                {"group": "1", "repetition": 1, "turn": 2, "classification": "PASS",
                 "checks": {"context": True}, "errors": []},
            ],
        }
        result = compare(baseline, candidate)
        self.assertEqual(result["regressions"][0]["turn"], 1)
        self.assertEqual(result["improvements"][0]["turn"], 2)
        self.assertIn("model", result["mismatched_manifest"])
        self.assertEqual(result["metric_delta"]["mean_ms"], 20.0)
        self.assertEqual(
            result["metric_delta"]["metrics.self_repair_success"], -0.5
        )

    def test_manifest_and_fixture_isolation(self):
        from tests.evaluations.eval_manifest import build_manifest

        config = SimpleNamespace(
            llm=SimpleNamespace(model_name="model"),
            embedding=SimpleNamespace(model="embedding"),
            rag=SimpleNamespace(mode="cases"),
        )
        root = Path(__file__).resolve().parents[1]
        fixture = root / "tests" / "evaluations" / "rag_retrieval.yaml"
        manifest = build_manifest(
            fixture=fixture,
            source=root,
            app_config=config,
            sql_case_fingerprint="fingerprint",
            jobs=3,
        )
        self.assertEqual(manifest["model"], "model")
        self.assertEqual(manifest["jobs"], 3)
        self.assertEqual(len(manifest["fixture_sha256"]), 64)
        self.assertEqual(manifest["rag_mode"], "cases")

        conflicting = SimpleNamespace(
            id=uuid4(),
            status="verified",
            split="train",
            question="查询2018年上半年每月商品销售额",
            family="1",
        )
        with self.assertRaises(ValueError):
            assert_case_fixture_isolation([conflicting])
