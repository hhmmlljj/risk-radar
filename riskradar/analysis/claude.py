"""Claude-backed analyzer. Tier 1 (every conversation): Claude Haiku 5.5. Tier 2 (score >= review line): Claude Opus 5.5.

Structured outputs (`messages.parse` with a Pydantic model) guarantee the FR-06 schema; we still validate and
retry. Only redacted text is ever sent (FR-07).
"""
import anthropic

from ..config import settings
from .schema import ConversationAnalysis

# USD per million tokens (input, output). Used for FR-24 cost tracking; keep in sync with the price list.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00), "claude-opus-5-5": (4.00, 20.00)}

SYSTEM = """You analyse e-commerce customer support conversations for a brand, to find customers at risk of \
churning, asking for refunds or filing chargebacks, so the brand can win them back in time.

Read the whole conversation. Turns are labelled CUSTOMER, AGENT (human support) or BOT (automation). \
Personal data has been replaced with tokens like [EMAIL] or [NAME]; that is expected.

Field guidance:
- topic: pick exactly one name from the topic list you are given.
- risk_intents: only intents the CUSTOMER expresses or clearly implies. refund = wants money back; chargeback = \
disputing or threatening to dispute with bank/card; cancellation = cancelling a subscription/membership/account; \
churn = says they will stop buying or switch brands; negative_review = threatens a public bad review.
- risk_score: how likely this customer is lost, refunds or charges back if nobody acts. 0-20 no risk, 21-50 \
mild, 51-75 real risk, 76-100 severe (explicit dispute, explicit leaving, angry repeat contact). An issue \
already resolved to the customer's satisfaction scores low even if it started badly.
- evidence_quote: copy one CUSTOMER sentence verbatim.
- summary and suggested_action: write them in the requested summary language. The action is one concrete step \
the brand's CX lead can take today."""


class ClaudeAnalyzer:
    def __init__(self, client: anthropic.Anthropic | None = None):
        self.client = client or anthropic.Anthropic()

    def _prompt(self, conversation_text: str, topics: list[str], competitors: list[str], summary_language: str) -> str:
        lang = {"en": "English", "zh": "Simplified Chinese"}.get(summary_language, "English")
        comp = ", ".join(competitors) if competitors else "(none listed)"
        return (f"Topic list: {', '.join(topics)}\nKnown competitors: {comp}\nSummary language: {lang}\n\n"
                f"<conversation>\n{conversation_text}\n</conversation>")

    def analyze(self, conversation_text: str, topics: list[str], competitors: list[str], summary_language: str,
                tier: int) -> tuple[ConversationAnalysis, str, int, int]:
        """Returns (analysis, model, input_tokens, output_tokens)."""
        prompt = self._prompt(conversation_text, topics, competitors, summary_language)
        messages = [{"role": "user", "content": prompt}]
        if tier == 1:
            model = settings.tier1_model
            response = self.client.messages.parse(
                model=model, max_tokens=4000, system=SYSTEM, messages=messages,
                output_format=ConversationAnalysis, output_config={"effort": "low"},
            )
        else:
            model = settings.tier2_model
            # Server-side fallback re-runs the request on another model if a safety classifier declines it.
            response = self.client.beta.messages.parse(
                model=model, max_tokens=8000, system=SYSTEM, messages=messages,
                output_format=ConversationAnalysis, output_config={"effort": "medium"},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            )
        if response.stop_reason == "refusal":
            raise RuntimeError(f"model declined the request ({model})")
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise ValueError("no valid structured output")
        result = response.parsed_output
        if result.topic not in topics:
            result.topic = "Other" if "Other" in topics else topics[-1]
        return result, response.model or model, response.usage.input_tokens, response.usage.output_tokens


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * pin + output_tokens * pout) / 1_000_000
