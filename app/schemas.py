
from typing import Literal

from pydantic import BaseModel


Priority = Literal["urgent", "high", "medium", "low"]


class EmailInput(BaseModel):
    sender: str
    subject: str
    body: str


class EmailAnalysis(BaseModel):
    category: str
    priority: Priority
    summary: str
    extracted_details: list[str]
    suggested_reply: str


class ReplyRequest(BaseModel):
    reply_text: str
