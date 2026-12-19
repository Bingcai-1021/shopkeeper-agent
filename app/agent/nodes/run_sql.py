"""
SQL 执行节点

负责执行最终 SQL，并记录查询结果。
它是当前 SQL 闭环的结束节点，执行完成后流程进入 END。
"""

import asyncio

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.sql_governance import (
    SqlRepairState,
    SqlStage,
    classify_exception,
    repair_guidance,
    sql_hash,
)
from app.agent.state import DataAgentState
from app.core.log import logger
from app.services.sql_execution_service import SqlExecutionService


async def run_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """Execute the validated SQL, with one classified repair path on failure."""
    writer = runtime.stream_writer
    step = "执行SQL"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # 这里拿到的可能是 generate_sql 直接通过校验的 SQL，也可能是 correct_sql 覆盖后的 SQL
        sql = state["sql"]
        dw_mysql_repository = runtime.context["dw_mysql_repository"]
        timeout = SqlExecutionService().config.max_execution_seconds

        # The server-side MAX_EXECUTION_TIME hint remains the first line of
        # defense. The client-side timeout also releases a wedged connection.
        async with asyncio.timeout(timeout + 1):
            result = await dw_mysql_repository.run(sql)
        logger.info(f"SQL执行结果：{result}")
        writer({"type": "progress", "step": step, "status": "success"})
        event = {"type": "result", "data": result}
        if state.get("retrieval_trace") is not None:
            event["retrieval_trace"] = state["retrieval_trace"]
        if state.get("case_trace") is not None:
            event["case_trace"] = state["case_trace"]
        validation = state.get("sql_validation") or {}
        event["sql_trace"] = {
            "validation": {
                "engine": validation.get("engine"),
                "sql_hash": validation.get("sql_hash"),
                "plan_hash": validation.get("plan_hash"),
                "checks": validation.get("checks", []),
                "cost": (
                    {
                        "estimated_rows": validation["cost"].get("estimated_rows"),
                        "full_scans": validation["cost"].get("full_scans", []),
                    }
                    if validation.get("cost")
                    else None
                ),
            },
            "repair": state.get("sql_repair_state"),
        }
        writer(event)

    except Exception as error:
        writer({"type": "progress", "step": step, "status": "error"})
        failure = classify_exception(error, stage=SqlStage.EXECUTE)
        repair = SqlRepairState.from_state(state.get("sql_repair_state"))
        refresh = repair.begin(
            failure,
            sql_hash(state.get("sql", "")),
            allow_refresh=bool(state.get("refresh_on_schema_error", False)),
        )
        logger.error(
            f"{step} failed category={failure.category} code={failure.code}: {error}"
        )
        if refresh is None:
            raise
        writer({"type": "progress", "step": "定向修复SQL", "status": "running"})
        return {
            "error": f"{failure.message}\n修复要求：{repair_guidance(failure)}",
            "sql_repair_attempted": True,
            "sql_refresh_needed": (
                refresh["refresh_schema"] or refresh["refresh_metric"]
            ),
            "sql_repair_state": repair.model_dump(mode="json"),
            "sql_failure": failure.model_dump(mode="json"),
            "sql_validation": None,
        }
