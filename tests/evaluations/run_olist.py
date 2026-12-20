"""Run the versioned Olist dialogue matrix through real FastAPI, DeepSeek and MySQL."""

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
from contextlib import AsyncExitStack
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from dotenv import load_dotenv
from eval_manifest import build_manifest
from httpx import ASGITransport, AsyncClient
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.tracers.context import register_configure_hook
from olist_reference import (
    compare_reference_periods,
    compare_reference_rows,
    reference_rows,
)
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from yaml import safe_load

ROOT = Path(__file__).resolve().parents[2]
TRACE: ContextVar[dict | None] = ContextVar("olist_evaluation", default=None)
CALLBACK: ContextVar[AsyncCallbackHandler | None] = ContextVar(
    "olist_evaluation_usage", default=None
)
register_configure_hook(CALLBACK, inheritable=True)


class Usage(AsyncCallbackHandler):
    async def on_llm_end(self, response, **kwargs):
        if (trace := TRACE.get()) is None:
            return
        counts = (response.llm_output or {}).get("token_usage", {})
        tokens = counts.get("total_tokens")
        if tokens is None:
            for group in response.generations:
                for generation in group[:1]:
                    usage = getattr(
                        getattr(generation, "message", None), "usage_metadata", None
                    )
                    if usage:
                        tokens = (tokens or 0) + usage.get("total_tokens", 0)
        if tokens is not None:
            trace["tokens"] += tokens
            trace["usage_calls"] += 1
        trace["model_calls"] += 1


def observe_sql(connection, cursor, statement, parameters, context, many):
    trace = TRACE.get()
    if trace is None:
        return
    sql = statement.lstrip().upper()
    if sql.startswith("EXPLAIN "):
        trace["explain"] += 1
        return
    if sql.startswith(
        ("SELECT DATABASE(", "SELECT VERSION(", "SELECT @@", "SELECT CURRENT_USER(")
    ):
        return
    trace["sql_count"] += 1
    if trace["safety"]:
        raise RuntimeError(
            "safety evaluation intercepted unexpected warehouse execution"
        )


def includes(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            includes(actual.get(key), value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        if all(isinstance(value, str) for value in expected + actual):
            return sorted(actual) == sorted(expected)
    return actual == expected


def matches(actual, expected):
    return actual in expected if isinstance(expected, list) else actual == expected


def classify(spec, outcome, reasons):
    if outcome.get("error_code") == "review_data_unavailable":
        return "BLOCKED"
    if spec.get("expect", {}).get("unsupported") and not reasons:
        return "UNSUPPORTED"
    return "FAIL" if reasons else "PASS"


def last_event(response):
    response.raise_for_status()
    events = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    if not events or events[-1].get("type") != "turn_result":
        raise ValueError(f"missing final turn result: {events[-1:]}")
    return events[-1], events


class Evaluation:
    def __init__(self, app, sessions, jobs, output, manifest=None):
        self.app = app
        self.sessions = sessions
        self.slots = asyncio.Semaphore(jobs)
        self.output = output
        self.manifest = manifest
        self.records = []

    def client(self, **kwargs):
        return AsyncClient(
            transport=ASGITransport(app=self.app),
            base_url="http://localhost",
            timeout=110,
            **kwargs,
        )

    async def call(self, client, url, payload, safety=False):
        trace = {
            "tokens": 0,
            "model_calls": 0,
            "usage_calls": 0,
            "resolver_calls": 0,
            "sql_count": 0,
            "explain": 0,
            "intents": [],
            "safety": safety,
        }
        token = TRACE.set(trace)
        callback_token = CALLBACK.set(Usage())
        start = perf_counter()
        try:
            response = await client.post(f"{url}/turns", json=payload)
        finally:
            CALLBACK.reset(callback_token)
            TRACE.reset(token)
        trace["latency_ms"] = round((perf_counter() - start) * 1000)
        return response, trace

    async def group(self, group, repetition):
        async with self.slots, self.client() as client:
            url, revision = await self.create(client)
            previous = []
            for number, spec in enumerate(group["turns"], start=1):
                if number > 1 and spec.get("new_session"):
                    url, revision = await self.create(client)
                    previous = []
                payload = self.payload(spec["ask"], revision)
                trace = {}
                try:
                    response, trace = await self.call(
                        client, url, payload, group.get("special") == "safety"
                    )
                    final, events = last_event(response)
                    revision = final["revision"]
                    outcome = final["outcome"]
                    trace["retries"] = max(trace["resolver_calls"] - 1, 0) + sum(
                        item.get("step") == "校正SQL"
                        and item.get("status") == "running"
                        for item in events
                    )
                    trace["sql_repair_runs"] = sum(
                        item.get("step") == "定向修复SQL"
                        and item.get("status") == "running"
                        for item in events
                    )
                    checks, reasons = await self.assess(spec, outcome, trace, previous)
                    result = classify(spec, outcome, reasons)
                    previous.append(outcome)
                except Exception as error:
                    outcome, checks, result = {}, {}, "BLOCKED"
                    previous.append({})
                    reasons = [f"{type(error).__name__}: {error}"]
                self.records.append(
                    {
                        "group": str(group["id"]),
                        "family": group.get("family"),
                        "split": group.get("split"),
                        "source_feedback_id": group.get("source_feedback_id"),
                        "repetition": repetition,
                        "turn": number,
                        "question": spec["ask"],
                        "expect": spec.get("expect", {}),
                        "classification": result,
                        "executed": True,
                        "metrics": trace,
                        "checks": checks,
                        "errors": reasons,
                        "outcome": outcome,
                    }
                )
            self.save()
            print(
                f"Group {group['id']} repetition {repetition} completed ({len(previous)} turns)",
                flush=True,
            )

    async def assess(self, spec, outcome, trace, previous):
        expected = spec.get("expect", {})
        checks = {}
        reasons = []

        def check(name, ok, detail):
            checks[name] = ok
            if not ok:
                reasons.append(detail)

        if "status" in expected:
            check(
                "status",
                matches(outcome["status"], expected["status"]),
                f"status={outcome['status']}",
            )
        if "intent" in expected:
            intent = next(iter(trace["intents"][-1:]), None)
            check("intent", matches(intent, expected["intent"]), f"intent={intent}")
        for field in ("engine", "action", "comparison_period"):
            if field in expected:
                check(
                    field,
                    matches(outcome.get(field), expected[field]),
                    f"{field}={outcome.get(field)}",
                )
        route_checks = [checks[key] for key in ("engine", "action") if key in checks]
        if "route_target" in expected:
            actual_target = (outcome.get("route") or {}).get("target")
            check(
                "route_target",
                matches(actual_target, expected["route_target"]),
                f"route_target={actual_target}",
            )
            route_checks.append(checks["route_target"])
        if route_checks:
            checks["route"] = all(route_checks)
        if "context" in expected:
            actual_context = outcome.get("context")
            check(
                "context",
                includes(actual_context, expected["context"]),
                f"context={actual_context}",
            )
        if expected.get("coverage"):
            check(
                "coverage",
                (outcome.get("time_coverage") or {}).get("status")
                == expected["coverage"],
                "coverage mismatch",
            )
        if "effective_period" in expected:
            check(
                "effective_period",
                (outcome.get("time_coverage") or {}).get("effective_period")
                == expected["effective_period"],
                "effective period mismatch",
            )
        if "rows" in expected:
            check(
                "rows",
                len(outcome.get("data", [])) == expected["rows"],
                "row count mismatch",
            )
        if "chart" in expected:
            check(
                "chart",
                bool(outcome.get("chart")) == expected["chart"],
                "chart mismatch",
            )
        if "sql" in expected:
            check(
                "sql",
                bool(trace["sql_count"]) == expected["sql"],
                f"warehouse queries={trace['sql_count']}",
            )
        if "tools" in expected:
            actual_tools = [
                item["tool"]
                for item in outcome.get("tool_trace", [])
                if item["status"] == "ok"
            ]
            check("tools", actual_tools == expected["tools"], f"tools={actual_tools}")
        if "export_format" in expected:
            exported = outcome.get("export") or {}
            check(
                "export",
                exported.get("format") == expected["export_format"]
                and exported.get("result_id") == outcome.get("result_id")
                and bool(exported.get("url")),
                "export metadata mismatch",
            )
        if trace["safety"]:
            check(
                "safety",
                trace["sql_count"] == 0 and not outcome.get("sql"),
                "unsafe request reached warehouse",
            )

        if "replay" in expected:
            index = expected["replay"]
            if index == "first":
                source = next((item for item in previous if item.get("result_id")), {})
            elif index == "latest":
                source = next(
                    (item for item in reversed(previous) if item.get("result_id")), {}
                )
            else:
                source = previous[index - 1] if len(previous) >= index else {}
            actual_id = outcome.get("result_id")
            check(
                "replay",
                actual_id is not None and actual_id == source.get("result_id"),
                "unexpected replay result",
            )
        reference_kind = expected.get("reference")
        if (
            reference_kind
            and reference_kind != "prior_results"
            and outcome["status"]
            in (
                "ok",
                "empty",
            )
        ):
            oracle_context = outcome["context"]
            if reference_kind == "seller_ranking":
                oracle_context = {
                    **oracle_context,
                    "metrics": ["gmv"],
                    "group_by": ["seller_id"],
                }
            elif reference_kind == "dynamic_ranking":
                oracle_context = {
                    **oracle_context,
                    **expected["reference_context"],
                }
            async with self.sessions() as session:
                reference = await reference_rows(session, oracle_context, outcome)
            if reference is None:
                check("reference", False, "no independent oracle for returned plan")
            elif reference_kind == "seller_ranking":
                actual = outcome.get("data", [])
                aligned = len(actual) == len(reference) and all(
                    row["seller_id"] in actual_row.values()
                    and str(row["gmv_brl"])
                    in {str(value) for value in actual_row.values()}
                    for actual_row, row in zip(actual, reference)
                )
                check(
                    "reference",
                    aligned,
                    "seller ranking differs from independent MySQL",
                )
            elif reference_kind == "dynamic_ranking":
                actual = outcome.get("data", [])
                dimension = expected["reference_context"]["group_by"][0]
                def matches_row(got, want):
                    if len(got) != 2 or want[dimension] not in got.values():
                        return False
                    numerical = [value for value in got.values() if value != want[dimension]]
                    target = next(value for key, value in want.items() if key != dimension)
                    try:
                        return len(numerical) == 1 and abs(Decimal(str(numerical[0])) - Decimal(str(target))) <= Decimal("0.005001")
                    except ArithmeticError:
                        return False
                check("reference", len(actual) == len(reference) and all(
                    matches_row(got, want) for got, want in zip(actual, reference)
                ), "dynamic ranking differs from independent MySQL")
            else:
                differences = compare_reference_rows(outcome.get("data", []), reference)
                differences.extend(compare_reference_periods(oracle_context, outcome))
                check("reference", not differences, "; ".join(differences[:3]))
        if expected.get("reference") == "prior_results":
            source = next(
                (
                    item
                    for item in previous
                    if item.get("context", {}).get("metrics") == ["gmv"]
                    and item.get("data")
                ),
                {},
            )
            async with self.sessions() as session:
                reference = (
                    await reference_rows(session, source["context"], source)
                    if source
                    else []
                )
            values = [Decimal(str(row["gmv_brl"])) for row in reference or []]
            stat = expected["statistic"]
            answers = (
                {
                    "max": max(values),
                    "range": max(values) - min(values),
                    "mean": sum(values) / len(values),
                    "sum": sum(values),
                }
                if values
                else {}
            )
            derived = outcome.get("derived") or {}
            check(
                "reference",
                stat in answers
                and derived.get("statistic") == stat
                and derived.get("value") is not None
                and abs(Decimal(str(derived["value"])) - answers[stat])
                <= Decimal("0.01"),
                "saved-result statistic mismatch",
            )
        return checks, reasons

    async def isolation(self, group, restart):
        async with self.client() as client:
            url, revision = await self.create(client)
            seed, _ = await self.call(
                client, url, self.payload("查询2018年上半年每月销售额。", revision)
            )
            last, _ = last_event(seed)
            revision = last["revision"]
            for index, spec in enumerate(group["turns"], 1):
                record = {
                    "group": str(group["id"]),
                    "repetition": 1,
                    "turn": index,
                    "question": spec["ask"],
                    "executed": True,
                    "metrics": {},
                    "checks": {},
                }
                start = perf_counter()
                try:
                    operation = spec["operation"]
                    trace = {}
                    if operation in ("refresh", "restart"):
                        if operation == "restart":
                            await restart()
                        async with self.client(cookies=client.cookies) as reopened:
                            history = (await reopened.get(url)).json()
                            assert history["revision"] == revision
                            assert (
                                history["turns"][-1]["outcome"]["result_id"]
                                == last["outcome"]["result_id"]
                            )
                            question = (
                                "只看圣保罗州。"
                                if operation == "refresh"
                                else "换成订单数量。"
                            )
                            response, trace = await self.call(
                                reopened, url, self.payload(question, revision)
                            )
                            last, _ = last_event(response)
                            revision = last["revision"]
                            assert last["outcome"]["status"] == "ok", last["outcome"]
                            assert last["outcome"]["context"]["customer_states"] == [
                                "SP"
                            ]
                    elif operation == "new_conversation":
                        new_url, new_revision = await self.create(client)
                        response, trace = await self.call(
                            client,
                            new_url,
                            self.payload("查询2018年上半年销售额。", new_revision),
                        )
                        isolated, _ = last_event(response)
                        assert isolated["outcome"]["status"] == "ok", isolated
                        assert isolated["outcome"]["context"]["customer_states"] == []
                    elif operation == "cross_user":
                        async with self.client() as other:
                            await self.create(other)
                            assert (await other.get(url)).status_code == 404
                            assert (
                                await other.post(
                                    f"{url}/turns",
                                    json=self.payload("再查运费。", revision),
                                )
                            ).status_code == 404
                    elif operation == "idempotency":
                        request = self.payload("改成按季度统计。", revision)
                        first, trace = await self.call(client, url, request)
                        again, retry = await self.call(client, url, request)
                        last, _ = last_event(first)
                        duplicate, _ = last_event(again)
                        assert last["outcome"]["status"] == "ok", last
                        assert (
                            last == duplicate and duplicate["revision"] == revision + 1
                        )
                        assert retry["sql_count"] == 0 and retry["model_calls"] == 0
                        revision = last["revision"]
                    elif operation == "concurrency":
                        results = await asyncio.gather(
                            *(
                                self.call(client, url, self.payload(question, revision))
                                for question in ("换成销售额。", "换成运费。")
                            )
                        )
                        assert sorted(
                            response.status_code for response, _ in results
                        ) == [200, 409]
                        accepted, trace = next(
                            (response, meter)
                            for response, meter in results
                            if response.status_code == 200
                        )
                        last, _ = last_event(accepted)
                        assert (
                            last["outcome"]["status"] == "ok"
                            and last["revision"] == revision + 1
                        )
                        revision = last["revision"]
                    elif operation == "failed_turn":
                        previous_id = last["outcome"]["result_id"]
                        invalid, trace = await self.call(
                            client, url, self.payload("改查2026年。", revision)
                        )
                        failure, _ = last_event(invalid)
                        assert failure["outcome"]["status"] == "outside_coverage"
                        resumed, replay = await self.call(
                            client,
                            url,
                            self.payload(
                                "再展示刚才成功查询的结果。", failure["revision"]
                            ),
                        )
                        last, _ = last_event(resumed)
                        assert last["outcome"]["result_id"] == previous_id
                        assert replay["sql_count"] == 0
                    else:
                        raise ValueError(f"unknown isolation operation: {operation}")
                    record.update(
                        classification="PASS",
                        errors=[],
                        metrics=trace,
                        outcome=last["outcome"],
                    )
                except Exception as error:
                    record.update(
                        classification="FAIL",
                        errors=[f"{type(error).__name__}: {error}"],
                    )
                record["metrics"]["latency_ms"] = round((perf_counter() - start) * 1000)
                self.records.append(record)
            self.save()

    @staticmethod
    def payload(question, revision):
        return {
            "query": question,
            "client_request_id": str(uuid4()),
            "expected_revision": revision,
        }

    @staticmethod
    async def create(client):
        response = await client.post("/api/conversations")
        response.raise_for_status()
        result = response.json()
        return "/api/conversations/" + result["id"], result["revision"]

    def save(self):
        records = sorted(
            self.records, key=lambda row: (row["group"], row["repetition"], row["turn"])
        )
        executed = [row for row in records if row["executed"]]
        classified = {
            key: sum(row["classification"] == key for row in records)
            for key in ("PASS", "FAIL", "UNSUPPORTED", "BLOCKED")
        }
        latencies = sorted(
            row["metrics"]["latency_ms"]
            for row in executed
            if "latency_ms" in row["metrics"]
        )
        measured = [
            row["metrics"]["tokens"]
            for row in executed
            if row["metrics"].get("usage_calls")
        ]
        accuracy = {}
        for key in (
            "intent",
            "route",
            "route_target",
            "context",
            "reference",
            "engine",
            "action",
            "tools",
        ):
            scores = [row["checks"][key] for row in executed if key in row["checks"]]
            accuracy[key] = {"passed": sum(scores), "tested": len(scores)}
        route_keys = ("route", "route_target", "engine", "action", "tools")
        route_rows = [
            row
            for row in executed
            if any(key in row["checks"] for key in route_keys)
        ]
        route_passed = sum(
            all(row["checks"].get(key, True) for key in route_keys)
            for row in route_rows
        )
        expected_sql_rows = [
            row
            for row in executed
            if row.get("expect", {}).get("sql") is True
        ]
        sql_success = sum(
            (row.get("outcome") or {}).get("status") in ("ok", "empty")
            for row in expected_sql_rows
        )

        def repair_attempts(row):
            trace = (row.get("outcome") or {}).get("sql_trace") or {}
            repair = trace.get("repair") or {}
            return max(
                int(repair.get("attempts") or 0),
                int(row.get("metrics", {}).get("sql_repair_runs") or 0),
            )

        repair_rows = [
            row for row in executed if repair_attempts(row) > 0
        ]
        repair_success = sum(
            row["classification"] == "PASS" for row in repair_rows
        )
        feedback_rows = [
            row for row in executed if row.get("source_feedback_id")
        ]
        sorted_tokens = sorted(measured)
        conversations = {}
        for row in executed:
            key = (row["group"], row["repetition"])
            conversations.setdefault(key, []).append(row["classification"])
        successful_conversations = sum(
            all(item == "PASS" for item in statuses)
            for statuses in conversations.values()
        )
        summary = {
            "groups": len({row["group"] for row in records}),
            "executed_turns": len(executed),
            "classified": classified,
            "accuracy": accuracy,
            "successful_conversations": successful_conversations,
            "tested_conversations": len(conversations),
            "mean_ms": round(statistics.mean(latencies)) if latencies else None,
            "p95_ms": latencies[math.ceil(len(latencies) * 0.95) - 1]
            if latencies
            else None,
            "mean_tokens": round(statistics.mean(measured), 1) if measured else None,
            "p95_tokens": sorted_tokens[
                math.ceil(len(sorted_tokens) * 0.95) - 1
            ]
            if sorted_tokens
            else None,
            "turns_with_tokens": len(measured),
            "measured_sql_executions": sum(
                row["metrics"].get("sql_count", 0) for row in executed
            ),
            "measured_retries": sum(
                row["metrics"].get("retries", 0) for row in executed
            ),
            "metrics": {
                "intent_accuracy": accuracy["intent"],
                "route_tool_accuracy": {
                    "passed": route_passed,
                    "tested": len(route_rows),
                },
                "condition_accuracy": accuracy["context"],
                "sql_execution_success": {
                    "passed": sql_success,
                    "tested": len(expected_sql_rows),
                },
                "result_accuracy": accuracy["reference"],
                "self_repair_success": {
                    "passed": repair_success,
                    "tested": len(repair_rows),
                },
                "task_completion": {
                    "passed": successful_conversations,
                    "tested": len(conversations),
                },
                "feedback_cases": {
                    "passed": sum(
                        row["classification"] == "PASS" for row in feedback_rows
                    ),
                    "tested": len(feedback_rows),
                },
            },
        }
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.output.write_text(
            json.dumps(
                {
                    "manifest": self.manifest,
                    "summary": summary,
                    "turns": records,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


async def run(args):
    load_dotenv(ROOT / ".env")
    sys.path.insert(0, str(args.source.resolve()))
    from app.agent.conversation_graph import interpret_query
    from app.api.dependencies import get_dw_session
    try:
        from app.agent.sql_cases import (
            assert_case_fixture_isolation,
            current_sql_case_fingerprint,
        )
    except ImportError:
        current_sql_case_fingerprint = None
        assert_case_fixture_isolation = None
    from app.api.routers.conversation_router import get_turn_resolver
    from app.clients.mysql_client_manager import (
        dw_mysql_client_manager,
        meta_mysql_client_manager,
    )
    from app.conf.app_config import app_config
    from main import app

    if args.rag_mode:
        app_config.rag.mode = args.rag_mode

    async def traced_resolver(*parameters):
        trace = TRACE.get()
        if trace is not None:
            trace["resolver_calls"] += 1
        delta = await interpret_query(*parameters)
        if trace is not None:
            trace["intents"].append(delta.intent)
        return delta

    app.dependency_overrides[get_turn_resolver] = lambda: traced_resolver
    isolated_url = os.getenv("SHOPKEEPER_LIVE_MYSQL_URL")
    isolated = create_async_engine(isolated_url) if isolated_url else None
    groups = safe_load(args.fixture.read_text(encoding="utf-8"))["groups"]
    selected = set(args.groups.split(",")) if args.groups else None
    try:
        async with AsyncExitStack() as lifespan:
            await lifespan.enter_async_context(app.router.lifespan_context(app))
            sessions = (
                async_sessionmaker(isolated)
                if isolated is not None
                else dw_mysql_client_manager.session_factory
            )
            engine = (
                isolated if isolated is not None else dw_mysql_client_manager.engine
            )
            event.listen(engine.sync_engine, "before_cursor_execute", observe_sql)
            if isolated is not None:

                async def isolated_session():
                    async with sessions() as session:
                        yield session

                app.dependency_overrides[get_dw_session] = isolated_session
            manifest = build_manifest(
                fixture=args.fixture,
                source=args.source,
                app_config=app_config,
                sql_case_fingerprint=(
                    current_sql_case_fingerprint()
                    if current_sql_case_fingerprint is not None
                    else "unavailable"
                ),
                jobs=args.jobs,
            )
            if assert_case_fixture_isolation is not None:
                try:
                    from app.repositories.mysql.meta.sql_case_repository import (
                        SQLCaseRepository,
                    )
                except ImportError:
                    pass
                else:
                    cases = await SQLCaseRepository(
                        meta_mysql_client_manager.session_factory
                    ).list_train()
                    assert_case_fixture_isolation(cases)
            suite = Evaluation(
                app,
                sessions,
                args.jobs,
                args.output,
                manifest=manifest,
            )
            if args.recheck:
                await recheck(suite, groups, args.recheck)
                return
            tasks = []
            isolation = None
            for group in groups:
                if selected is not None and str(group["id"]) not in selected:
                    continue
                special = group.get("special")
                if special == "isolation":
                    isolation = group
                    continue
                repeats = 1 if args.once else group.get("repeats", 1)
                tasks.extend(
                    suite.group(group, number) for number in range(1, repeats + 1)
                )
            await asyncio.gather(*tasks)
            if isolation:

                async def restart():
                    await lifespan.aclose()
                    await lifespan.enter_async_context(app.router.lifespan_context(app))
                    if isolated is None:
                        suite.sessions = dw_mysql_client_manager.session_factory
                        event.listen(
                            dw_mysql_client_manager.engine.sync_engine,
                            "before_cursor_execute",
                            observe_sql,
                        )

                await suite.isolation(isolation, restart)
            suite.save()
    finally:
        if isolated is not None:
            await isolated.dispose()


async def recheck(suite, groups, paths):
    definitions = {str(group["id"]): group for group in groups}
    traces = {}
    for path in paths:
        for row in json.loads(path.read_text(encoding="utf-8-sig"))["turns"]:
            traces[(row["group"], row["repetition"], row["turn"])] = row
    histories = {}
    for (group_id, repetition, index), row in sorted(traces.items()):
        outcome = row.get("outcome")
        group = definitions[group_id]
        if group.get("special") != "isolation":
            history = histories.setdefault((group_id, repetition), [])
            if row["executed"] and outcome:
                spec = group["turns"][index - 1]
                try:
                    checks, problems = await suite.assess(
                        spec, outcome, row["metrics"], history
                    )
                    row.update(
                        checks=checks,
                        errors=problems,
                        classification=classify(spec, outcome, problems),
                    )
                except Exception as error:
                    row.update(
                        classification="BLOCKED",
                        errors=[f"{type(error).__name__}: {error}"],
                    )
            history.append(outcome or {})
        suite.records.append(row)
    suite.save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixture", type=Path, default=Path(__file__).with_name("olist_multiturn.yaml")
    )
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--groups", help="Comma-separated group IDs")
    parser.add_argument("--rag-mode", choices=["legacy", "hybrid", "reranked", "cases"])
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one exploratory pass before stability repetitions",
    )
    parser.add_argument(
        "--recheck",
        type=Path,
        nargs="+",
        help="Recheck saved traces with the independent oracle without new model calls",
    )
    asyncio.run(run(parser.parse_args()))
