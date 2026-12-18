"""Derived, lightweight conversation memory and owner preferences."""

import math
import struct
from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.agent.olist_catalog import DIMENSIONS, METRICS, PAYMENT_TYPES
from app.models.base import Base


class MemoryEntry(Base):
    __tablename__ = "agent_memory_entry"
    __table_args__ = (UniqueConstraint("conversation_id", "position"),)

    turn_id: Mapped[str] = mapped_column(
        ForeignKey("agent_conversation_turn.id"), primary_key=True
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("agent_conversation.id"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    topic_id: Mapped[str] = mapped_column(String(36), nullable=False)
    result_id: Mapped[str | None] = mapped_column(String(36))
    ordinal: Mapped[int | None] = mapped_column(Integer)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    embedding_model: Mapped[str | None] = mapped_column(String(160))

    def as_dict(self) -> dict:
        vector = (
            list(struct.unpack(f"<{len(self.embedding) // 4}f", self.embedding))
            if self.embedding is not None
            else None
        )
        return {
            "turn_id": self.turn_id,
            "position": self.position,
            "topic_id": self.topic_id,
            "result_id": self.result_id,
            "ordinal": self.ordinal,
            **self.record,
            "embedding": vector,
            "embedding_model": self.embedding_model,
        }


class ConversationSummary(Base):
    __tablename__ = "agent_conversation_summary"

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("agent_conversation.id"), primary_key=True
    )
    topic_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    covered_through_position: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False)


class UserMemory(Base):
    __tablename__ = "agent_user_memory"

    owner: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    preferences: Mapped[list] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


MEMORY_TABLES = (
    MemoryEntry.__table__,
    ConversationSummary.__table__,
    UserMemory.__table__,
)


def search_text(question: str, context: dict | None) -> str:
    """Preserve the user's phrasing and attach the confirmed business concepts."""
    if not context:
        return question
    parts = [question]
    for metric in context.get("metrics", []):
        if metric in METRICS:
            parts.append(f"{METRICS[metric].label} {metric}")
    for dimension in context.get("group_by", []):
        parts.append(f"{DIMENSIONS.get(dimension, dimension)} {dimension}")
    period = context.get("period")
    if period:
        parts.append(f"{period['start']} 至 {period['end']}")
    parts.extend(context.get("customer_states", []))
    parts.extend(context.get("product_categories", []))
    parts.extend(
        PAYMENT_TYPES.get(payment, payment)
        for payment in context.get("payment_types", [])
    )
    if task := context.get("exploration"):
        parts.append(task)
    return " ".join(parts)


def make_record(question: str, outcome: dict) -> dict:
    rows = outcome.get("data")
    context = outcome.get("context")
    return {
        "question": question,
        "status": outcome["status"],
        "message": outcome.get("message", ""),
        "action": outcome.get("action"),
        "context": context,
        "time_coverage": outcome.get("time_coverage"),
        "comparison_period": outcome.get("comparison_period"),
        "comparison_coverage": outcome.get("comparison_coverage"),
        "row_count": len(rows) if isinstance(rows, list) else None,
        "truncated": bool(outcome.get("truncated")),
        "search_text": search_text(question, context),
    }


def pack_embedding(embedding: list[float]) -> bytes:
    if not embedding or not all(math.isfinite(value) for value in embedding):
        raise ValueError("无效的历史语义向量。")
    return struct.pack(f"<{len(embedding)}f", *embedding)


async def apply_preference(
    session: AsyncSession,
    owner: str,
    change: dict,
    turn_id: str,
    now: datetime,
) -> None:
    # Concurrent changes from different conversations must serialize on the
    # same owner. The dialect upsert creates the lockable row when absent.
    values = {"owner": owner, "version": 0, "preferences": [], "updated_at": now}
    dialect = session.get_bind().dialect.name
    if dialect == "mysql":
        insert = mysql_insert(UserMemory).values(**values)
        await session.execute(
            insert.on_duplicate_key_update(owner=insert.inserted.owner)
        )
    elif dialect == "sqlite":
        insert = sqlite_insert(UserMemory).values(**values)
        await session.execute(insert.on_conflict_do_nothing(index_elements=["owner"]))
    else:
        raise ValueError(f"不支持记忆存储方言 {dialect}。")
    memory = await session.get(UserMemory, owner, with_for_update=True)
    key, scope = change["key"], change.get("metric_scope")
    operation = change["operation"]
    if operation not in ("set", "forget"):
        raise ValueError("无效的用户偏好操作。")
    preferences = [
        item
        for item in memory.preferences
        if not (
            item["key"] == key
            and (
                item.get("metric_scope") == scope
                or operation == "forget"
                and change.get("all_scopes", False)
            )
        )
    ]
    if operation == "set":
        preferences.append(
            {
                "key": key,
                "metric_scope": scope,
                "value": change["value"],
                "updated_at": now.isoformat(),
                "source_turn_id": turn_id,
            }
        )
    memory.preferences = preferences
    memory.updated_at = now
    memory.version += 1
