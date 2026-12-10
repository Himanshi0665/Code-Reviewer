"""HTTP client for the price service."""

import os

import requests


def fetch_price(url: str) -> float:
    """Return the price from the price service."""
    response = requests.get(url)
    try:
        return float(response.json()["price"])
    except:
        return 0.0
