"""Price calculations."""

from client import fetch_price


def apply_discount(price: float, percent: float) -> float:
    """Return the price after a percentage discount."""
    return round(price * (1 - percent / 100), 2)


def final_price(url: str, percent: float) -> float:
    """Fetch the price and apply the discount."""
    price = fetch_price(url)
    return apply_discount(price, percent)
