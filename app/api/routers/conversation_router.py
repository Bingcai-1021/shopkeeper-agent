"""Conversation endpoints. Every read or write is scoped to the browser owner."""

import asyncio
import hashlib
import json
import secrets
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.agent.context_manager import ContextManager
from app.agent.conversation_graph import Resolver, conversation_graph, interpret_query
from app.agent.feedback import FeedbackSubmission
from app.api.dependencies import get_dw_session, get_query_service
from app.clients.mysql_client_manager import meta_mysql_client_manager
from app.core.context import request_id_ctx_var
from app.core.log import logger
from app.repositories.mysql.meta.conversation_repository import (
    ConversationConflict,
    ConversationNotFound,
    ConversationRepository,
)
from app.repositories.mysql.meta.feedback_repository import (
    FeedbackConflict,
    FeedbackRepository,
)
from app.services.feedback_service import FeedbackService
from app.services.query_service import QueryService

conversation_router = APIRouter(prefix="/api/conversations")
OWNER_COOKIE = "shopkeeper_conversation_owner"


class TurnRequest(BaseModel):
    query: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    client_request_id: UUID
    expected_revision: int = Field(ge=0)


def get_conversation_repository() -> ConversationRepository:
    return ConversationRepository(meta_mysql_client_manager.session_factory)


def get_feedback_repository() -> FeedbackRepository:
    return FeedbackRepository(meta_mysql_client_manager.session_factory)


def get_turn_resolver() -> Resolver:
    return interpret_query


Repository = Annotated[ConversationRepository, Depends(get_conversation_repository)]


def owner_for(token: str | None) -> str:
    if not token:
        raise HTTPException(status_code=404, detail="会话不存在。")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@conversation_router.get("")
async def list_conversations(
    request: Request, response: Response, repository: Repository
):
    response.headers["Cache-Control"] = "private, no-store"
    token = request.cookies.get(OWNER_COOKIE)
    return await repository.list_conversations(owner_for(token)) if token else []


@conversation_router.post("", status_code=201)
async def create_conversation(
    request: Request, response: Response, repository: Repository
):
    token = request.cookies.get(OWNER_COOKIE) or secrets.token_urlsafe(32)
    conversation_id = await repository.create(owner_for(token))
    response.set_cookie(
        OWNER_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        max_age=30 * 86400,
    )
    return {"id": conversation_id, "revision": 0, "turns": []}


@conversation_router.get("/{conversation_id}")
async def get_conversation(
    conversation_id: UUID, request: Request, repository: Repository
):
    try:
        return await repository.history(
            str(conversation_id), owner_for(request.cookies.get(OWNER_COOKIE))
        )
    except ConversationNotFound as error:
        raise HTTPException(status_code=404, detail="会话不存在。") from error


@conversation_router.post("/{conversation_id}/turns")
async def submit_turn(
    conversation_id: UUID,
    payload: TurnRequest,
    request: Request,
    repository: Repository,
    warehouse: Annotated[AsyncSession, Depends(get_dw_session)],
    resolver: Annotated[Resolver, Depends(get_turn_resolver)],
    query_service: Annotated[QueryService, Depends(get_query_service)],
):
    owner = owner_for(request.cookies.get(OWNER_COOKIE))
    conversation_key = str(conversation_id)
    try:
        claimed = await repository.claim(
            conversation_key,
            owner,
            str(payload.client_request_id),
            payload.expected_revision,
            payload.query,
        )
    except ConversationNotFound as error:
        raise HTTPException(status_code=404, detail="会话不存在。") from error
    except ConversationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    async def load_result(reference):
        return await repository.query_result(conversation_key, owner, reference)

    context_manager = ContextManager(repository, query_service.embedding_client)

    async def stream():
        outcome, revision = claimed.outcome, claimed.revision
        delta = None
        memory_change = None
        route_decision = None
        if outcome is None:
            try:
                # Leave time for one RAG repair within the repository's two-minute lease.
                async with asyncio.timeout(90):
                    async for mode, data in conversation_graph.astream(
                        {
                            "query": payload.query,
                            "previous": claimed.context,
                            "is_pending": claimed.is_pending,
                            "as_of": date.today(),
                        },
                        context={
                            "warehouse": warehouse,
                            "resolver": resolver,
                            "load_result": load_result,
                            "explore": query_service.explore,
                            "lookup_knowledge": getattr(
                                query_service, "lookup_knowledge", None
                            ),
                            "context_manager": context_manager,
                            "turn": claimed,
                        },
                        stream_mode=["values", "custom"],
                    ):
                        if mode == "custom":
                            yield sse(data)
                        else:
                            outcome = data.get("outcome", outcome)
                            if data.get("delta") is not None:
                                delta = data["delta"]
                            if data.get("preference_change") is not None:
                                memory_change = data["preference_change"]
                            if data.get("route") is not None:
                                route_decision = data["route"]
            except asyncio.CancelledError:
                # A disconnect can cancel the stream. The lease also allows retry after process loss.
                await asyncio.shield(
                    repository.finish(
                        conversation_key,
                        owner,
                        claimed.turn_id,
                        {"status": "interrupted", "message": "查询已中断。"},
                    )
                )
                raise
            except Exception as error:
                logger.error(
                    "Turn {} failed ({}): {}",
                    claimed.turn_id,
                    type(error).__name__,
                    error,
                )
                outcome = {
                    "status": "error",
                    "message": "本轮查询失败，可保留原条件重试。",
                    "error_code": "turn_timeout"
                    if isinstance(error, TimeoutError)
                    else "turn_execution_failed",
                }
                if route_decision is not None:
                    outcome["route"] = route_decision.model_dump(mode="json")

            outcome = outcome or {"status": "error", "message": "本轮没有返回结果。"}
            outcome.setdefault("trace_id", str(request_id_ctx_var.get()))
            topic_id = claimed.topic_id
            new_topic = delta is not None and (
                delta.intent == "new_topic" or delta.start_new
            )
            if new_topic and outcome["status"] in ("ok", "empty", "clarification"):
                topic_id = claimed.turn_id
            if delta is not None and delta.intent == "reset":
                topic_id = claimed.turn_id
            try:
                revision = await repository.finish(
                    conversation_key,
                    owner,
                    claimed.turn_id,
                    outcome,
                    topic_id=topic_id,
                    preference_change=memory_change,
                )
            except ConversationConflict as error:
                yield sse({"type": "error", "message": str(error)})
                return
            if outcome["status"] in ("ok", "empty", "clarification"):
                context_manager.schedule_summary_refresh(
                    conversation_key, owner, topic_id
                )
        yield sse(
            {
                "type": "turn_result",
                "turn_id": claimed.turn_id,
                "revision": revision,
                "outcome": outcome,
            }
        )

    return StreamingResponse(stream(), media_type="text/event-stream")


@conversation_router.post("/{conversation_id}/turns/{turn_id}/feedback")
async def submit_feedback(
    conversation_id: UUID,
    turn_id: str,
    payload: FeedbackSubmission,
    request: Request,
    repository: Repository,
    feedback_repository: Annotated[
        FeedbackRepository, Depends(get_feedback_repository)
    ],
):
    owner = owner_for(request.cookies.get(OWNER_COOKIE))
    try:
        record = await FeedbackService(repository, feedback_repository).submit(
            owner=owner,
            conversation_id=str(conversation_id),
            turn_id=turn_id,
            submission=payload,
        )
    except ConversationNotFound as error:
        raise HTTPException(status_code=404, detail="会话或轮次不存在。") from error
    except FeedbackConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return record.as_user_dict()


@conversation_router.get("/{conversation_id}/turns/{turn_id}/feedback")
async def get_feedback(
    conversation_id: UUID,
    turn_id: str,
    request: Request,
    repository: Repository,
    feedback_repository: Annotated[
        FeedbackRepository, Depends(get_feedback_repository)
    ],
):
    owner = owner_for(request.cookies.get(OWNER_COOKIE))
    try:
        await repository.turn(str(conversation_id), owner, turn_id)
    except ConversationNotFound as error:
        raise HTTPException(status_code=404, detail="会话或轮次不存在。") from error
    record = await feedback_repository.get_for_turn(owner, turn_id)
    return record.as_user_dict() if record else None
