"""Retrieve owned historical results and maintain bounded, evidence-linked summaries."""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent.olist_catalog import Dimension, Metric, PaymentType
from app.agent.query_context import Category, DateRange, StateCode, StateRole


class HistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metrics: tuple[Metric, ...] = ()
    dimensions: tuple[Dimension, ...] = ()
    period: DateRange | None = None
    period_match: Literal["exact", "overlap"] = "exact"
    customer_states: tuple[StateCode, ...] = ()
    state_role: StateRole | None = None
    state_mode: Literal["include", "exclude"] | None = None
    payment_types: tuple[PaymentType, ...] = ()
    product_categories: tuple[Category, ...] = ()
    semantic_text: str | None = Field(default=None, max_length=2000)
    result_only: bool = True

    @property
    def has_criteria(self) -> bool:
        return any(
            (
                self.metrics,
                self.dimensions,
                self.period,
                self.customer_states,
                self.state_role,
                self.state_mode,
                self.payment_types,
                self.product_categories,
            )
        )


_CONTROL_ACTIONS = frozenset({"preference", "forget", "reset"})
_RESULT_ACTIONS = frozenset({"reference"})
_COMPLETE_STATUSES = frozenset({"ok", "empty", "notice", "clarification"})
_PUBLIC_FIELDS = (
    "turn_id",
    "position",
    "topic_id",
    "question",
    "message",
    "status",
    "action",
    "result_id",
    "ordinal",
    "context",
    "time_coverage",
    "comparison_period",
    "comparison_coverage",
    "row_count",
    "truncated",
)


def _structural_match(query: HistoryQuery, entry: dict) -> bool:
    context = entry.get("context") or {}
    if query.metrics and not set(query.metrics).issubset(context.get("metrics") or ()):
        return False
    for requested, field in (
        (query.dimensions, "group_by"),
        (query.customer_states, "customer_states"),
        (query.payment_types, "payment_types"),
        (query.product_categories, "product_categories"),
    ):
        if requested and set(requested) != set(context.get(field) or ()):
            return False
    if query.state_role and query.state_role != context.get("state_role", "customer"):
        return False
    if query.state_mode or query.customer_states:
        mode = context.get("state_mode") or (
            "include" if context.get("customer_states") else None
        )
        if (query.state_mode or "include") != mode:
            return False
    if query.period:
        try:
            actual = DateRange.model_validate(context.get("period"))
        except ValidationError:
            return False
        if query.period_match == "exact":
            return actual == query.period
        return actual.start < query.period.end and query.period.start < actual.end
    return True


def _terms(text: str) -> set[str]:
    """Use word tokens and Chinese bigrams without adding another tokenizer."""
    parts = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold())
    tokens = set()
    for part in parts:
        if "\u3400" <= part[0] <= "\u9fff" and len(part) > 1:
            tokens.update(part[index : index + 2] for index in range(len(part) - 1))
        else:
            tokens.add(part)
    return tokens


def _lexical_score(question_terms: set[str], text: str) -> float:
    entry_terms = _terms(text)
    if not question_terms or not entry_terms:
        return 0.0
    return (
        2 * len(question_terms & entry_terms) / (len(question_terms) + len(entry_terms))
    )


def _cosine(first: Sequence[float], second: Sequence[float]) -> float | None:
    if not first or not second or len(first) != len(second):
        return None
    norm = math.hypot(*first) * math.hypot(*second)
    if not norm or not math.isfinite(norm):
        return None
    similarity = sum(a * b for a, b in zip(first, second, strict=True)) / norm
    return max(0.0, min(1.0, similarity)) if math.isfinite(similarity) else None


def _public_entry(entry: dict) -> dict:
    result = {key: entry[key] for key in _PUBLIC_FIELDS if key in entry}
    for field, length in (("question", 320), ("message", 200)):
        if field in result:
            result[field] = str(result[field] or "")[:length]
    return result


def choose_candidate(candidates: list[dict]) -> dict | None:
    """Accept only a unique structured match or a clear text/semantic winner."""
    if not candidates:
        return None
    best = candidates[0]
    if not best.get("search_complete", True):
        return None
    candidate_count = best.get("candidate_count", len(candidates))
    if candidate_count == 1 and best.get("criteria_match"):
        return best
    if not best.get("semantic_complete", True):
        return None
    margin = best.get(
        "score_margin",
        best["score"] - candidates[1]["score"]
        if len(candidates) > 1
        else best["score"],
    )
    semantic = best.get("semantic_score")
    lexical = best.get("lexical_score", 0.0)
    if margin >= 0.06 and (
        (semantic is not None and semantic >= 0.72) or lexical >= 0.55
    ):
        return best
    return None


class HistoryRetriever:
    def __init__(
        self,
        repository,
        embedding_client,
        *,
        embedding_model: str,
        limit: int = 512,
        top_k: int = 5,
        timeout: float = 2.0,
        summarizer: Callable[[list[dict]], Awaitable[list[dict]]] | None = None,
        summary_timeout: float = 25.0,
    ):
        self.repository = repository
        self.embedding_client = embedding_client
        self.embedding_model = embedding_model
        self.limit = limit
        self.top_k = top_k
        self.timeout = timeout
        self.summary_timeout = summary_timeout
        self.summarizer = summarizer

    async def search(
        self,
        conversation_id: str,
        owner: str,
        query: HistoryQuery,
        *,
        topic_id: str | None = None,
    ) -> list[dict]:
        query = HistoryQuery.model_validate(query)
        if not query.has_criteria and not query.semantic_text:
            return []
        rows = await self.repository.memory_entries(
            conversation_id, owner, limit=self.limit
        )
        complete = len(rows) < self.limit
        candidates = {}
        for row in sorted(rows, key=lambda item: item["position"]):
            if topic_id is not None and row.get("topic_id") != topic_id:
                continue
            if row.get("status") not in _COMPLETE_STATUSES:
                continue
            if row.get("action") in _CONTROL_ACTIONS:
                continue
            if query.result_only and (
                not row.get("result_id")
                or row.get("status") not in ("ok", "empty")
                or row.get("action") in _RESULT_ACTIONS
            ):
                continue
            if not _structural_match(query, row):
                continue
            key = row.get("result_id") if query.result_only else row["turn_id"]
            candidates.setdefault(key, row)
        if not candidates:
            return []

        result_rows = list(candidates.values())
        query_vector, vectors, vector_complete = await self._vectors(
            conversation_id, owner, query.semantic_text, result_rows
        )
        terms = _terms(query.semantic_text or "")
        latest = max(row["position"] for row in result_rows)
        ranked = []
        for row in result_rows:
            lexical = _lexical_score(terms, self._text(row))
            semantic = _cosine(query_vector, vectors.get(row["turn_id"], []))
            # Normalize by the available evidence, keeping recency a weak signal.
            score, weight = 0.0, 0.0
            if query.has_criteria:
                score += 0.4
                weight += 0.4
            if terms:
                score += 0.1 * lexical
                weight += 0.1
            if semantic is not None:
                score += 0.45 * semantic
                weight += 0.45
            if not query.has_criteria and lexical < 0.2 and (semantic or 0) < 0.55:
                continue
            relevance = score / weight
            recency = row["position"] / max(latest, 1)
            ranked.append(
                {
                    **_public_entry(row),
                    "score": 0.95 * relevance + 0.05 * recency,
                    "lexical_score": lexical,
                    "semantic_score": semantic,
                    "criteria_match": query.has_criteria,
                    "search_complete": complete,
                    "semantic_complete": not query_vector or vector_complete,
                    "match_kind": "mixed"
                    if query.has_criteria and semantic is not None
                    else "structured"
                    if query.has_criteria
                    else "semantic"
                    if semantic is not None
                    else "lexical",
                }
            )
        ranked.sort(key=lambda item: (-item["score"], item["position"]))
        if ranked:
            ranked[0]["candidate_count"] = len(ranked)
            ranked[0]["score_margin"] = (
                ranked[0]["score"] - ranked[1]["score"]
                if len(ranked) > 1
                else ranked[0]["score"]
            )
        return ranked[: self.top_k]

    @staticmethod
    def _text(row: dict) -> str:
        return str(row.get("search_text") or row.get("question") or "")[:1200]

    async def _vectors(
        self, conversation_id: str, owner: str, text: str | None, rows: list[dict]
    ) -> tuple[list[float], dict[str, list[float]], bool]:
        if not text or self.embedding_client is None:
            return [], {}, True
        vectors = {
            row["turn_id"]: row["embedding"]
            for row in rows
            if row.get("embedding_model") == self.embedding_model
            and row.get("embedding")
        }
        query_vector = []
        new_vectors = {}
        try:
            async with asyncio.timeout(self.timeout):
                query_vector = await self.embedding_client.aembed_query(text)
                if not query_vector:
                    return [], {}, False
                missing = [row for row in rows if row["turn_id"] not in vectors]
                for start in range(0, len(missing), 32):
                    batch = missing[start : start + 32]
                    embedded = await self.embedding_client.aembed_documents(
                        [self._text(row) for row in batch]
                    )
                    if len(embedded) != len(batch):
                        break
                    for row, vector in zip(batch, embedded, strict=True):
                        if _cosine(query_vector, vector) is not None:
                            vectors[row["turn_id"]] = new_vectors[row["turn_id"]] = (
                                vector
                            )
        except Exception:
            # Structured and lexical evidence remain usable if embeddings fail.
            pass
        if new_vectors:
            try:
                async with asyncio.timeout(self.timeout):
                    if hasattr(self.repository, "save_embeddings"):
                        await self.repository.save_embeddings(
                            conversation_id, owner, new_vectors, self.embedding_model
                        )
                    else:
                        for turn_id, vector in new_vectors.items():
                            await self.repository.save_embedding(
                                conversation_id,
                                owner,
                                turn_id,
                                vector,
                                self.embedding_model,
                            )
            except Exception:
                pass
        complete = all(
            _cosine(query_vector, vectors.get(row["turn_id"], ())) is not None
            for row in rows
        )
        return query_vector, vectors, complete

    async def update_summary(
        self,
        conversation_id: str,
        owner: str,
        topic_id: str,
        entries: list[dict],
        *,
        recent_window: int = 4,
        min_new: int = 8,
        max_chars: int = 1800,
    ) -> dict | None:
        previous = await self.repository.load_summary(conversation_id, owner, topic_id)
        covered = (previous or {}).get("covered_through_position", 0)
        matching = sorted(
            (row for row in entries if row.get("topic_id") == topic_id),
            key=lambda row: row["position"],
        )
        older = matching[:-recent_window] if recent_window else matching
        added = [row for row in older if row["position"] > covered]
        if len(added) < min_new:
            return previous

        items = list((previous or {}).get("items", ()))
        dialogue = []
        for entry in added:
            if entry.get("action") in _CONTROL_ACTIONS:
                continue
            if entry.get("action") in _RESULT_ACTIONS:
                continue
            if entry.get("status") not in _COMPLETE_STATUSES:
                continue
            if entry.get("context"):
                plan = entry["context"]
                compact = {
                    key: value
                    for key, value in plan.items()
                    if value is not None and value != [] and value != ()
                }
                description = f"{str(entry.get('question', ''))[:120]} " + json.dumps(
                    compact, ensure_ascii=False, separators=(",", ":"), default=str
                )
                if entry.get("result_id"):
                    description += f" [{entry['result_id']}]"
                items.append(
                    {
                        "turn_id": entry["turn_id"],
                        "position": entry["position"],
                        "text": description[:520],
                    }
                )
            else:
                dialogue.append(_public_entry(entry))

        summaries = {}
        if dialogue and self.summarizer:
            try:
                async with asyncio.timeout(self.summary_timeout):
                    proposals = await self.summarizer(dialogue)
                allowed_ids = {row["turn_id"] for row in dialogue}
                summaries = {
                    proposal["turn_id"]: proposal["summary"][:260]
                    for proposal in proposals
                    if proposal.get("turn_id") in allowed_ids
                    and isinstance(proposal.get("summary"), str)
                }
            except Exception:
                pass
        for row in dialogue:
            description = summaries.get(
                row["turn_id"],
                f"{row.get('question', '')[:120]} — {row.get('message', '')[:120]}",
            )
            items.append(
                {
                    "turn_id": row["turn_id"],
                    "position": row["position"],
                    "text": description,
                }
            )
        # Keep provenance for exactly the remaining material after compression.
        kept = []
        remaining = max_chars
        for item in reversed(sorted(items, key=lambda item: item.get("position", 0))):
            if remaining <= 1:
                break
            line = str(item["text"])[: remaining - 1]
            kept.append({**item, "text": line})
            remaining -= len(line) + 1
        kept.reverse()
        summary = {
            "conversation_id": conversation_id,
            "topic_id": topic_id,
            "covered_through_position": added[-1]["position"],
            "summary": "\n".join(item["text"] for item in kept),
            "source_turn_ids": list(dict.fromkeys(item["turn_id"] for item in kept)),
            "items": kept,
            "version": int((previous or {}).get("version", 0)) + 1,
        }
        await self.repository.save_summary(conversation_id, owner, topic_id, summary)
        # Reload after CAS, since another maintenance request might have won.
        return await self.repository.load_summary(conversation_id, owner, topic_id)
