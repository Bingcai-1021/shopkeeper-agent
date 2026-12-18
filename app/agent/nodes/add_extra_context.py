"""
额外上下文补全节点

负责在 SQL 生成前补齐不来自召回结果、但模型必须知道的运行环境信息
当前包括日期信息和数据库方言/版本，后续可继续扩展权限、租户、时区等上下文
"""

from datetime import date

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.state import DataAgentState, DateInfoState, DBInfoState
from app.core.log import logger

OLIST_DATASET_NOTES = """
Olist 是 2016 年 9 月至 2018 年 10 月的历史快照，金额单位 BRL。
订单头 orders 每笔订单一行。客户位置通过 orders.customer_id = customers.customer_id 查询。
一笔订单可有多件商品和多条支付记录。禁止按 order_id 直接连接订单明细和支付明细做求和。
按订单汇总商品金额、运费、实付时，使用 order_financials 与 orders 的一对一关联。
按商品、品类、卖家统计时，从 order_items 出发，分别通过 product_id 或 seller_id 关联对应维表。
商品和支付两个粒度的金额需要同时展示时，先各自在目标粒度汇总，并明确如何归属。
品类级销售额用商品行金额。支付方式级支付额用支付记录金额。
按客户州分组使用 customers.customer_state（圣保罗州 SP，里约热内卢州 RJ）。
复购用 customers.customer_unique_id。同一个 customer_id 不代表买家在其他订单中的身份。
"""


async def add_extra_context(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """补齐 SQL 生成所需的日期和数据库环境信息"""

    writer = runtime.stream_writer
    step = "添加额外上下文"
    writer({"type": "progress", "step": step, "status": "running"})
    try:
        dw_mysql_repository = runtime.context["dw_mysql_repository"]

        # 当前日期信息会帮助模型处理“今天 本月 本季度 最近 N 天”等相对时间表达
        today = date.fromisoformat(state["as_of"]) if state.get("as_of") else date.today()
        date_str = today.strftime("%Y-%m-%d")
        weekday = today.strftime("%A")
        quarter = f"Q{(today.month - 1) // 3 + 1}"
        date_info = DateInfoState(date=date_str, weekday=weekday, quarter=quarter)

        # 数据库方言和版本会影响函数名 日期运算 limit 语法等 SQL 细节
        db = await dw_mysql_repository.get_db_info()
        db_info = DBInfoState(**db)
        db_info["dataset_notes"] = OLIST_DATASET_NOTES.strip()
        logger.info(f"数据库信息：{db_info}")
        logger.info(f"日期信息：{date_info}")

        writer({"type": "progress", "step": step, "status": "success"})
        return {"date_info": date_info, "db_info": db_info}

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
