"""USD conversions used by native Stripe checkout."""

from decimal import Decimal, DecimalException, ROUND_HALF_UP

STRIPE_MIN_AMOUNT_CENTS = 50


def usd_to_cents(amount: float | int | str | Decimal) -> int:
    try:
        dollars = Decimal(str(amount))
        if not dollars.is_finite() or dollars < 0:
            raise ValueError("USD amount must be finite and non-negative")
        return int((dollars * 100).to_integral_value(rounding=ROUND_HALF_UP))
    except DecimalException as exc:
        raise ValueError("Invalid USD amount") from exc


def format_usd_cents(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"
