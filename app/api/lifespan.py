"""
FastAPI 应用生命周期管理

负责在服务启动时初始化外部客户端，在服务关闭时释放连接资源。
这些客户端是应用级资源，适合在 lifespan 中创建一次并复用，而不是每个请求
重复初始化。
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.clients.embedding_client_manager import embedding_client_manager
from app.clients.es_client_manager import es_client_manager
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import CONVERSATION_TABLES
from app.repositories.mysql.meta.feedback_repository import FEEDBACK_TABLES
from app.repositories.mysql.meta.sql_case_repository import SQL_CASE_TABLES


@asynccontextmanager
async def lifespan(app: FastAPI):
    """管理应用启动和关闭两个阶段的外部资源"""

    # 启动阶段：先建立各类外部服务客户端，后续依赖函数会从 manager 中取已初始化对象
    qdrant_client_manager.init()
    embedding_client_manager.init()
    es_client_manager.init()
    meta_mysql_client_manager.init()
    dw_mysql_client_manager.init()

    try:
        async with meta_mysql_client_manager.engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=(*CONVERSATION_TABLES, *SQL_CASE_TABLES, *FEEDBACK_TABLES),
            )
        yield
    finally:
        await qdrant_client_manager.close()
        await es_client_manager.close()
        await meta_mysql_client_manager.close()
        await dw_mysql_client_manager.close()
