"""FR-12: revenue at risk = risk score / 100 x customer's 12-month order value. None means 'amount unknown'."""


def revenue_at_risk(risk_score: int, order_value_12m: float | None) -> float | None:
    if order_value_12m is None:
        return None
    return round(risk_score / 100 * order_value_12m, 2)


def fmt_money(value: float | None) -> str:
    return "amount unknown" if value is None else f"${value:,.0f}"
