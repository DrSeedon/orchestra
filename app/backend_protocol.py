"""Backend protocol — structural typing contract for agent backends."""

from typing import AsyncIterator, Optional, Protocol, runtime_checkable

from app.events import AgentEvent


@runtime_checkable
class BackendLike(Protocol):
    @property
    def session_id(self) -> Optional[str]: ...
    async def connect(self) -> None: ...
    async def send(self, message: str) -> None: ...
    async def events(self) -> AsyncIterator[AgentEvent]: ...
    async def interrupt(self) -> bool | None: ...
    async def disconnect(self) -> None: ...


class CodexWriterConflictError(RuntimeError):
    """The native thread has an owner this session cannot submit through."""

    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        super().__init__(f"Codex thread {thread_id} already has an active writer")

    def envelope(self) -> dict:
        return {
            "code": "CODEX_WRITER_CONFLICT",
            "message": str(self),
            "retryable": True,
            "outcome_unknown": False,
            "details": {"thread_id": self.thread_id},
        }
