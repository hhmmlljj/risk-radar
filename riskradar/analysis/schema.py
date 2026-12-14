"""FR-06: the fixed set of fields produced for every conversation."""
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Sentiment = Literal["negative", "neutral", "positive"]
Intent = Literal["refund", "chargeback", "cancellation", "churn", "negative_review"]
PROMPT_VERSION = "2026-12-04.1"


class ConversationAnalysis(BaseModel):
    language: str = Field(description="ISO 639-1 code of the customer's language, e.g. en, de, fr, es")
    topic: str = Field(description="Exactly one topic name from the brand's topic list")
    sub_topic: str = Field(description="A short free-text sub-topic, 2-5 words")
    sentiment_start: Sentiment
    sentiment_end: Sentiment
    urgency: Literal["low", "medium", "high"]
    risk_intents: list[Intent] = Field(description="Every risk intent the customer expresses; empty if none")
    competitor_mentioned: str | None = Field(description="Competitor brand the customer names, else null")
    risk_score: int = Field(ge=0, le=100, description="0-100 likelihood this customer churns, refunds or charges back")
    evidence_quote: str = Field(description="Verbatim customer sentence that best supports the score")
    summary: str = Field(description="1-2 sentence summary in the requested summary language")
    suggested_action: str = Field(description="One concrete next step for the brand, in the summary language")

    @field_validator("risk_intents")
    @classmethod
    def dedupe(cls, v):
        return list(dict.fromkeys(v))
