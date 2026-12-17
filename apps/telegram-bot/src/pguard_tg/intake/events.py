from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


@dataclass(frozen=True)
class IncomingMessage:
    chat_id: int
    message_id: int
    kind: Literal['post', 'comment', 'chat_message']
    edited: bool
    date: datetime
    body: str | None
    skip: str | None = None
    parent: int | None = None
    root_post: int | None = None
    automatic: bool = False
    message_thread_id: int | None = None


class ContextMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', hide_input_in_errors=True)
    message_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4096)


class MessageEvent(ContextMessage):
    event_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1, le=2147483647)
    profile_id: str = Field(min_length=1, max_length=128)
    queue: Literal['live'] = 'live'
    context_expected: bool
    context: list[ContextMessage] = Field(max_length=1)
