"""FR-07: remove emails, phone numbers, street addresses and card numbers before any LLM call.

Also removes the customer's own name when we know it from Gorgias (cheap extra protection).
Redacted text is what we store; originals stay in Gorgias behind the ticket link.
"""
import re

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
CARD = re.compile(r"(?<!\d)(?:\d[ \-]?){12,18}\d(?!\d)")
PHONE = re.compile(
    r"(?<![\w])(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.\-]?\d{3,4}[\s.\-]?\d{3,4}(?![\w])"
)
STREET_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|Way|Place|Pl|Terrace|"
    r"Parkway|Pkwy|Circle|Cir|Highway|Hwy|Strasse|Straße|Rue|Calle)"
)
ADDRESS = re.compile(
    r"\b\d{1,6}\s+(?:[A-Za-z][\w'\-]*\.?\s+){0,4}(?i:" + STREET_SUFFIX + r")\b\.?"
    r"(?:,?\s*(?i:Apt|Apartment|Suite|Unit|#)\.?\s*[\w\-]+)?"
    r"(?:,\s*[A-Za-z][A-Za-z.'\-]*(?:\s[A-Za-z][A-Za-z.'\-]*){0,3})?"
    r"(?:,?\s*[A-Z]{2}\b)?(?:\s+\d{5}(?:-\d{4})?)?"
)
POSTCODE_LINE = re.compile(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")  # "CA 94107"


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _card_sub(match: re.Match) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if 13 <= len(digits) <= 19 and _luhn_ok(digits):
        return "[CARD]"
    return match.group(0)


def redact(text: str, names: list[str] | None = None) -> str:
    if not text:
        return text
    out = EMAIL.sub("[EMAIL]", text)
    out = CARD.sub(_card_sub, out)
    out = ADDRESS.sub("[ADDRESS]", out)
    out = POSTCODE_LINE.sub("[ADDRESS]", out)
    out = PHONE.sub(lambda m: "[PHONE]" if len(re.sub(r"\D", "", m.group(0))) >= 9 else m.group(0), out)
    for name in names or []:
        for part in sorted({name.strip(), *name.strip().split()}, key=len, reverse=True):
            if len(part) >= 3:
                out = re.sub(rf"\b{re.escape(part)}\b", "[NAME]", out, flags=re.IGNORECASE)
    return out


def contains_pii(text: str) -> bool:
    """Used by tests and the sampling check: does any FR-07 category survive?"""
    if EMAIL.search(text):
        return True
    for m in CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return True
    for m in PHONE.finditer(text):
        if len(re.sub(r"\D", "", m.group(0))) >= 9:
            return True
    return bool(ADDRESS.search(text))
