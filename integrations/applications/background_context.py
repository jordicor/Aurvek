"""Server-owned authority for one background application turn."""

from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal

from .models import ApplicationContext


@dataclass
class BackgroundTurn:
    app_id: str
    conversation_id: int
    operation_id: str
    supervision_id: str
    budget_usd: Decimal
    token: str = field(repr=False)
    native_operation_id: str | None = None
    wait_receipt: dict | None = None
    wait_committed: bool = False
    prepare_message: Callable[[ApplicationContext], Awaitable[str]] | None = field(default=None, repr=False)

    def authority(self):
        return {"supervision_id": self.supervision_id, "activation_id": self.operation_id, "token": self.token}

    def matches(self, scope):
        return scope.app_id == self.app_id and scope.conversation_id == self.conversation_id


_background: ContextVar[BackgroundTurn | None] = ContextVar("application_background", default=None)


def current_background():
    return _background.get()


@contextmanager
def bind_background(turn):
    token = _background.set(turn)
    try:
        yield
    finally:
        _background.reset(token)
