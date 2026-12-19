"""SQL validation node for the RAG workflow.

All failures are classified before deciding whether a targeted repair is
allowed. Security and infrastructure failures never enter the repair loop.
"""

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.query_context import QueryContext
from app.agent.sql_governance import (
    SqlFailure,
    SqlRepairState,
    SqlStage,
    SqlValidationResult,
    classify_exception,
    repair_guidance,
    sql_hash,
)
from app.agent.state import DataAgentState
from app.core.log import logger
from app.services.sql_execution_service import SqlExecutionService


def _validation_payload(result: SqlValidationResult | None, failure: SqlFailure | None):
    return {
        "sql_validation": result.model_dump(mode="json") if result else None,
        "sql_failure": failure.model_dump(mode="json") if failure else None,
    }


async def validate_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """Validate SQL, classify the failure, and route only safe repairs."""
    writer = runtime.stream_writer
    step = "校验SQL"
    writer({"type": "progress", "step": step, "status": "running"})
    service = SqlExecutionService()
    plan = QueryContext.model_validate(state.get("query_plan") or {})

    try:
        result = await service.validate_rag_explain(
            runtime.context["dw_mysql_repository"],
            state["sql"],
            plan,
        )
    except Exception as error:
        writer({"type": "progress", "step": step, "status": "error"})
        failure = classify_exception(error, stage=SqlStage.VALIDATE)
        repair = SqlRepairState.from_state(state.get("sql_repair_state"))
        refresh = repair.begin(
            failure,
            sql_hash(state["sql"]),
            allow_refresh=bool(state.get("refresh_on_schema_error", False)),
        )
        logger.warning(
            "SQL 校验失败 category={} code={} SQL={}\n错误：{}",
            failure.category,
            failure.code,
            state["sql"],
            failure.message,
        )
        if refresh is not None:
            writer({"type": "progress", "step": "定向修复SQL", "status": "running"})
            return {
                "error": f"{failure.message}\n修复要求：{repair_guidance(failure)}",
                "sql_repair_attempted": True,
                "sql_refresh_needed": (
                    refresh["refresh_schema"] or refresh["refresh_metric"]
                ),
                "sql_repair_state": repair.model_dump(mode="json"),
                "sql_validation": None,
                "sql_failure": failure.model_dump(mode="json"),
            }
        raise

    writer({"type": "progress", "step": step, "status": "success"})
    logger.info("SQL 校验通过")
    repair = SqlRepairState.from_state(state.get("sql_repair_state"))
    if repair.attempts:
        repair.status = "repaired"
    return {
        "error": None,
        "sql_repair_attempted": bool(state.get("sql_repair_attempted")),
        "sql_refresh_needed": False,
        "sql_repair_state": repair.model_dump(mode="json"),
        **_validation_payload(result, None),
    }
