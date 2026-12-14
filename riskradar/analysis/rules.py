"""Offline analyzer: deterministic keyword rules that fill every FR-06 field.

It exists so the whole product runs (and tests run) without an LLM key. It is a stand-in, not the product:
switch ANALYZER=claude for real analysis. Tier 2 here is a stricter re-read of the same conversation.
"""
import re

from .schema import ConversationAnalysis

INTENT_PATTERNS = {
    "chargeback": r"charge ?back|dispute|my bank|credit card company|card company|report (?:you|this)",
    "refund": r"refund|money back|reimburse|return (?:it|the|this|my)",
    "cancellation": r"cancel (?:my |the )?(?:subscription|membership|account|plan)|unsubscribe|cancel it",
    "churn": r"last order|never (?:buy|order|shop)|switching to|done with (?:you|this)|won'?t be (?:ordering|back)|leaving|cheaper option",
    "negative_review": r"1[- ]star|one[- ]star|bad review|leave a review|trustpilot|tell everyone|better business bureau",
}
INTENT_WEIGHT = {"chargeback": 85, "churn": 70, "cancellation": 65, "negative_review": 60, "refund": 55}
TOPIC_RULES = [
    ("Billing and payments", r"charged twice|double charge|charged|dispute|chargeback|payment"),
    ("Damaged item", r"broken|damaged|crushed|defective|cracked"),
    ("Subscription", r"subscription|membership|\bboxes\b"),
    ("Wrong item", r"wrong (?:item|size|colou?r)|got pink|instead of|ordered .* (?:in|and) got"),
    ("Returns and refunds", r"refund|return|money back"),
    ("Shipping delay", r"\blate\b|delayed|stuck|hasn'?t (?:updated|arrived)|still waiting"),
    ("Order status", r"where is my order|tracking|when will|arrive"),
    ("Sizing and fit", r"\bsize\b|run(?:s)? small|run(?:s)? large|\bfit\b"),
    ("Product quality", r"quality|nothing like|poor|stopped working"),
    ("Address change", r"address"),
    ("Discounts and promotions", r"discount|promo|code\b|coupon"),
    ("Praise", r"love|amazing|thank you so much|great service"),
]
NEG = r"ridiculous|disappointed|frustrat|terrible|awful|angry|worst|unacceptable|done|never|no thanks|too little|still|broken|late|poor|crushed|annoyed"
POS = r"thank|thanks|love|amazing|great|perfect|awesome|appreciate"
URGENT = r"today|immediately|asap|urgent|right now|by (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow)"
LANG_HINTS = {"de": r"\b(?:und|nicht|bitte|meine|bestellung|ich)\b", "fr": r"\b(?:je|mon|ma|commande|merci|pas|est)\b",
              "es": r"\b(?:mi|pedido|gracias|por favor|quiero|no es)\b"}
ACTIONS = {
    "en": {"chargeback": "Call or email today: confirm the charge issue, refund the duplicate and ask them to withdraw the dispute.",
           "churn": "Personal note from the CX lead with an apology and a goodwill credit; fix the root cause they named.",
           "cancellation": "Offer a pause or skip instead of cancelling, plus a discount on the next order.",
           "negative_review": "Reach out before they post: resolve the issue and ask what would make it right.",
           "refund": "Confirm the refund timeline in writing today; offer an exchange or credit with a bonus.",
           None: "No action needed."},
    "zh": {"chargeback": "今天致电或发邮件：确认扣款问题、退回重复扣款，并请客户撤回拒付。",
           "churn": "由客服主管亲自致歉并提供补偿券；解决客户提到的根本问题。",
           "cancellation": "建议暂停或跳过一期而非取消，并提供下单折扣。",
           "negative_review": "在客户发差评前主动联系，解决问题并询问如何弥补。",
           "refund": "今天书面确认退款时间；提供换货或附赠礼的店铺积分。",
           None: "无需处理。"},
}
INTENT_ZH = {"chargeback": "拒付", "churn": "流失", "cancellation": "取消订阅", "negative_review": "差评", "refund": "退款"}


def _turns(text: str) -> list[tuple[str, str]]:
    out = []
    for line in text.splitlines():
        m = re.match(r"\[[^\]]+\]\s+(CUSTOMER|AGENT|BOT):\s*(.*)", line)
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def _sentiment(text: str) -> str:
    neg = len(re.findall(NEG, text, re.I))
    pos = len(re.findall(POS, text, re.I))
    if neg > pos:
        return "negative"
    if pos > neg:
        return "positive"
    return "neutral"


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def analyze(conversation_text: str, topics: list[str], competitors: list[str], summary_language: str = "en",
            tier: int = 1) -> ConversationAnalysis:
    turns = _turns(conversation_text)
    customer = [t for r, t in turns if r == "CUSTOMER"] or [conversation_text]
    all_customer = " ".join(customer)

    intents, evidence = [], None
    for intent, pat in sorted(INTENT_PATTERNS.items(), key=lambda kv: -INTENT_WEIGHT[kv[0]]):
        if re.search(pat, all_customer, re.I):
            intents.append(intent)
            if evidence is None:
                evidence = next((s for c in customer for s in _sentences(c) if re.search(pat, s, re.I)), None)
    evidence = (evidence or _sentences(customer[-1])[0] if customer[-1] else "")[:240]

    s_start, s_end = _sentiment(customer[0]), _sentiment(customer[-1])
    urgency = "high" if ("chargeback" in intents or re.search(URGENT, all_customer, re.I)) else (
        "medium" if s_end == "negative" or intents else "low")

    if intents:
        score = max(INTENT_WEIGHT[i] for i in intents) + 4 * (len(intents) - 1)
    else:
        score = 25 if s_end == "negative" else 10 if s_end == "neutral" else 3
    if s_end == "negative":
        score += 8
    if urgency == "high":
        score += 5
    if len(customer) >= 2 and s_end == "negative":
        score += 5
    if s_end == "positive" and turns and turns[-1][0] == "CUSTOMER":
        score -= 30
    if tier == 2:
        # reviewer pass: discount risk when the brand already resolved it and the customer went quiet
        last_role = turns[-1][0] if turns else "CUSTOMER"
        if last_role in ("AGENT", "BOT") and len(customer) == 1 and "chargeback" not in intents:
            score -= 12
        if "refund" in intents and re.search(r"no refund|still no|still waiting", all_customer, re.I):
            score += 6
    score = max(0, min(100, score))

    topic = "Other"
    for name, pat in TOPIC_RULES:
        if name in topics and re.search(pat, all_customer, re.I):
            topic = name
            break
    if topic == "Other" and "Other" not in topics and topics:
        topic = topics[-1]

    comp = next((c for c in competitors if re.search(rf"\b{re.escape(c)}\b", all_customer, re.I)), None)
    if not comp:
        m = re.search(r"switching to ([A-Z][\w&]+)|cheaper option at ([A-Z][\w&]+)", all_customer)
        comp = (m.group(1) or m.group(2)) if m else None

    lang = next((code for code, pat in LANG_HINTS.items() if len(re.findall(pat, all_customer, re.I)) >= 3), "en")
    main = intents[0] if intents else None
    if summary_language == "zh":
        summary = (f"客户咨询「{topic}」问题，结束时情绪为{ {'negative': '负面', 'neutral': '中性', 'positive': '正面'}[s_end] }。"
                   + (f"表达了{ '、'.join(INTENT_ZH[i] for i in intents) }意图。" if intents else "无明显流失风险。"))
    else:
        summary = (f"Customer contacted support about {topic.lower()}; sentiment went from {s_start} to {s_end}. "
                   + (f"Signals: {', '.join(i.replace('_', ' ') for i in intents)}." if intents else "No churn or refund signal."))
    return ConversationAnalysis(
        language=lang, topic=topic, sub_topic=(main or topic).replace("_", " ")[:40], sentiment_start=s_start,
        sentiment_end=s_end, urgency=urgency, risk_intents=intents, competitor_mentioned=comp, risk_score=score,
        evidence_quote=evidence, summary=summary, suggested_action=ACTIONS.get(summary_language, ACTIONS["en"])[main],
    )
