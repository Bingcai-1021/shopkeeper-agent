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

REPAIRABLE_MYSQL_ERROR_CODES = {
    1052,  # 列引用不明确
    1054,  # 列不存在
    1055,  # 列不符合 GROUP BY 要求
    1064,  # SQL 语法错误
    1066,  # 表名或别名重复
    1140,  # 聚合列与非聚合列混用
    1146,  # 表不存在
}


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
        if (
            isinstance(error, DBAPIError)
            and error.orig is not None
            and error.orig.args
            and error.orig.args[0] in REPAIRABLE_MYSQL_ERROR_CODES
            and not state.get("sql_repair_attempted", False)
        ):
            logger.info(f"SQL 校验失败，准备修正：{error}")
            return {"error": str(error), "sql_repair_attempted": True}

        logger.error(f"{step} failed: {error}")
        raise

    writer({"type": "progress", "step": step, "status": "success"})
    logger.info("SQL 校验通过")
    return {"error": None}
