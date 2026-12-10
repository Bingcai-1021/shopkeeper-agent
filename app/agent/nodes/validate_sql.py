"""
SQL 校验节点

执行前通过 MySQL EXPLAIN 校验候选 SQL。已知可修复错误最多触发一次校正。
"""

from langgraph.runtime import Runtime
from sqlalchemy.exc import DBAPIError

from app.agent.context import DataAgentContext
from app.agent.state import DataAgentState
from app.core.log import logger
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.dw.scoped_olist_query import ExplorationPlanMismatch

REPAIRABLE_MYSQL_ERROR_CODES = {
    1052,  # 列引用不明确
    1054,  # 列不存在
    1055,  # 列不符合 GROUP BY 要求
    1064,  # SQL 语法错误
    1066,  # 表名或别名重复
    1140,  # 聚合列与非聚合列混用
    1146,  # 表不存在
}
SCHEMA_ERROR_CODES = {1052, 1054, 1146}


async def validate_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """校验 SQL，并返回 error 字段控制后续条件分支"""

    writer = runtime.stream_writer
    step = "校验SQL"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        dw_mysql_repository: DWMySQLRepository = runtime.context["dw_mysql_repository"]
        await dw_mysql_repository.validate(state["sql"])
    except Exception as error:
        writer({"type": "progress", "step": step, "status": "error"})
        db_error = error.orig if isinstance(error, DBAPIError) else None
        code = db_error.args[0] if db_error is not None and db_error.args else None
        detail = str(db_error if db_error is not None else error)
        logger.warning("SQL 校验失败，候选 SQL：{}\n错误：{}", state["sql"], detail)
        if not state.get("sql_repair_attempted", False) and (
            isinstance(error, ExplorationPlanMismatch)
            or isinstance(code, int)
            and code in REPAIRABLE_MYSQL_ERROR_CODES
        ):
            return {
                "error": detail,
                "sql_repair_attempted": True,
                "sql_refresh_needed": state.get("refresh_on_schema_error", False)
                and (
                    isinstance(error, ExplorationPlanMismatch)
                    or isinstance(code, int)
                    and code in SCHEMA_ERROR_CODES
                ),
            }
        raise

    writer({"type": "progress", "step": step, "status": "success"})
    logger.info("SQL 校验通过")
    return {"error": None}
