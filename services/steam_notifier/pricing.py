"""Exact Steam CNY amounts and comparisons against previously known store lows."""
from decimal import Decimal, InvalidOperation
from typing import Any


def price_cents(value: Any, currency: str = "CNY") -> int | None:
    if not isinstance(value, dict) or value.get("currency") != currency:
        return None
    amount_int = value.get("amountInt")
    if isinstance(amount_int, bool) or not isinstance(amount_int, int) or amount_int < 0:
        return None
    try:
        if Decimal(str(value["amount"])) * 100 != amount_int:
            return None
    except (KeyError, InvalidOperation, ValueError):
        return None
    return amount_int


def classify_price(price, previous_low, provider_low, *, bootstrap=False):
    known_lows = [value for value in (previous_low, provider_low) if value is not None]
    if not known_lows:
        return "unknown", None
    trusted_low = min(known_lows)
    if not bootstrap and previous_low is not None and price < previous_low:
        if provider_low is None or price <= provider_low:
            return "new_low", min(price, trusted_low)
    if price <= trusted_low:
        return "historical_low", min(price, trusted_low)
    return "discount", trusted_low


def money(cents):
    return "未知" if cents is None else f"¥{Decimal(cents) / 100:.2f}"
