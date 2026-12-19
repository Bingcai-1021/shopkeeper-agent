"""Download saved query results after checking browser and conversation ownership."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.agent.query_context import ResultById
from app.api.routers.conversation_router import OWNER_COOKIE, Repository, owner_for
from app.repositories.mysql.meta.conversation_repository import ConversationNotFound
from app.tools.export_data import ExportFormat, render_export

export_router = APIRouter(prefix="/api/conversations")


@export_router.get("/{conversation_id}/results/{result_id}/export")
async def export_saved_result(
    conversation_id: UUID,
    result_id: UUID,
    request: Request,
    repository: Repository,
    format: ExportFormat = "csv",
) -> Response:
    try:
        source = await repository.query_result(
            str(conversation_id),
            owner_for(request.cookies.get(OWNER_COOKIE)),
            ResultById(result_id=result_id),
        )
    except ConversationNotFound as error:
        raise HTTPException(status_code=404, detail="查询结果不存在。") from error
    if source is None:
        raise HTTPException(status_code=404, detail="查询结果不存在。")
    try:
        content = render_export(source, format)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="没有可导出的查询结果。") from error
    return Response(
        content=content,
        media_type="text/csv" if format == "csv" else "application/json",
        headers={
            "Content-Disposition": f'attachment; filename="olist-result-{result_id}.{format}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
