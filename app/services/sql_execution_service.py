"""Shared SQL preflight, cost, and classification adapters."""

from typing import Any, Literal

from sqlalchemy.exc import DBAPIError

from app.agent.query_context import QueryContext
from app.agent.sql_governance import (
    SqlCategory,
    SqlFailure,
    SqlGovernanceError,
    SqlStage,
    SqlValidationResult,
    classify_exception,
    cost_failure,
    validate_sql_static,
)
from app.conf.app_config import SqlGovernanceConfig, app_config


class SqlExecutionService:
    """Adds database EXPLAIN checks to the shared static governance rules."""

    def __init__(self, config: SqlGovernanceConfig | None = None):
        self.config = config or app_config.sql

    def static_validate(
        self,
        sql: str,
        *,
        engine: Literal["structured", "rag"],
        context: QueryContext | None = None,
    ) -> SqlValidationResult:
        return validate_sql_static(
            sql,
            engine=engine,
            context=context,
            config=self.config,
        )

    def check_cost(self, estimate: dict[str, Any] | None) -> None:
        failure = cost_failure(estimate, self.config)
        if failure is not None:
            raise SqlGovernanceError(failure)

    async def validate_structured(
        self,
        session,
        sql: str,
        context: QueryContext | None = None,
    ) -> SqlValidationResult:
        """Validate compiled SQL and obtain a bounded EXPLAIN estimate."""
        result = self.static_validate(
            sql,
            engine="structured",
            context=context,
        )
        from app.repositories.mysql.dw.dw_mysql_repository import (
            DWMySQLRepository,
        )

        estimate = await DWMySQLRepository(session).validate(sql)
        self.check_cost(estimate)
        return result.model_copy(
            update={"cost": estimate, "guarded_sql": sql}
        )

    async def validate_rag_explain(
        self,
        repository,
        sql: str,
        context: QueryContext | None = None,
    ) -> SqlValidationResult:
        """Validate RAG SQL together with the repository's EXPLAIN result."""
        # Keep the existing guard/EXPLAIN path first: it also performs the
        # scoped rewrite and owns the final executable statement.
        estimate = await repository.validate(sql)
        result = self.static_validate(sql, engine="rag", context=context)
        self.check_cost(estimate)
        return result.model_copy(
            update={
                "cost": estimate,
                "guarded_sql": getattr(repository, "validated_sql", None),
            }
        )

    async def execute_read_only(self, session, operation):
        """Retry one transient connection failure for a read-only statement.

        The retry is infrastructure handling, not a SQL repair: permissions,
        SQL safety, and semantic failures are never retried here.
        """
        try:
            return await operation()
        except DBAPIError as error:
            failure = classify_exception(error, stage=SqlStage.EXECUTE)
            if failure.category != SqlCategory.CONNECTION:
                raise
            rollback = getattr(session, "rollback", None)
            if rollback is not None:
                try:
                    await rollback()
                except Exception:
                    pass
            return await operation()

    @staticmethod
    def type_failure(
        category: SqlCategory,
        code: str,
        message: str,
        stage: SqlStage = SqlStage.EXECUTE,
    ) -> SqlFailure:
        return SqlFailure(
            category=category,
            code=code,
            stage=stage,
            message=message,
        )
