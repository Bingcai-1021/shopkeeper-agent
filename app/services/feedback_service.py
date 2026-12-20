"""Associate user feedback with the immutable execution evidence of one turn."""

from app.agent.feedback import (
    FeedbackReview,
    FeedbackSubmission,
    build_feedback_snapshot,
)
from app.repositories.mysql.meta.conversation_repository import ConversationRepository
from app.repositories.mysql.meta.feedback_repository import (
    AgentFeedback,
    FeedbackRepository,
)


class FeedbackService:
    def __init__(
        self,
        conversations: ConversationRepository,
        feedback: FeedbackRepository,
    ):
        self.conversations = conversations
        self.feedback = feedback

    async def submit(
        self,
        *,
        owner: str,
        conversation_id: str,
        turn_id: str,
        submission: FeedbackSubmission,
    ) -> AgentFeedback:
        turn = await self.conversations.turn(
            conversation_id, owner, turn_id
        )
        snapshot = build_feedback_snapshot(turn)
        return await self.feedback.upsert(
            owner=owner,
            conversation_id=conversation_id,
            turn_id=turn_id,
            submission=submission,
            snapshot=snapshot,
        )

    async def review(
        self,
        feedback_id: str,
        review: FeedbackReview,
    ) -> AgentFeedback:
        return await self.feedback.review(feedback_id, review)

    async def get(
        self, feedback_id: str, *, owner: str | None = None
    ) -> AgentFeedback | None:
        return await self.feedback.get(feedback_id, owner=owner)
