"""Tool plans and request-bound dependencies."""

from dataclasses import dataclass, field
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

ToolName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_.-]*$", max_length=80)
]
StepId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$", max_length=80)
]


@dataclass(frozen=True)
class ToolContext:
    """Dependencies assembled by the server, never by a model-generated plan."""

    owner: str | None = None
    conversation_id: str | None = None
    warehouse: Any = None
    dependencies: dict[str, Any] = field(default_factory=dict)

    def get(self, name: str, default: Any = None) -> Any:
        return self.dependencies.get(name, default)


class ToolStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: StepId
    tool: ToolName
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: tuple[StepId, ...] = ()


class ToolPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    steps: tuple[ToolStep, ...] = Field(min_length=1, max_length=32)


class ToolExecutionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
