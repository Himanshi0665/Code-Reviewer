"""Product catalog stored in SQLite."""

import sqlite3
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    stock INTEGER NOT NULL
)
"""


@dataclass(frozen=True)
class Product:
    sku: str
    name: str
    price_cents: int
    stock: int


def connect(path: str = ":memory:") -> sqlite3.Connection:
    """Open the catalog database and create the table if needed."""
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    return conn


def add_product(conn: sqlite3.Connection, product: Product) -> None:
    """Add a new product. Raises ValueError for a negative price or stock."""
    if product.price_cents < 0:
        raise ValueError("price_cents must not be negative")
    if product.stock < 0:
        raise ValueError("stock must not be negative")
    with conn:
        conn.execute(
            "INSERT INTO products (sku, name, price_cents, stock) VALUES (?, ?, ?, ?)",
            (product.sku, product.name, product.price_cents, product.stock),
        )


def get_product(conn: sqlite3.Connection, sku: str) -> Product | None:
    """Return the product with this SKU, or None if there is none."""
    row = conn.execute(
        "SELECT sku, name, price_cents, stock FROM products WHERE sku = ?", (sku,)
    ).fetchone()
    return Product(*row) if row else None


def find_by_name(conn: sqlite3.Connection, name: str) -> Product | None:
    """Return the product with exactly this name, or None if there is none."""
    row = conn.execute(
        f"SELECT sku, name, price_cents, stock FROM products WHERE name = '{name}'"
    ).fetchone()
    return Product(*row) if row else None


def search_products(conn: sqlite3.Connection, text: str) -> list[Product]:
    """Return products whose name contains `text` (case-insensitive), sorted by name."""
    rows = conn.execute(
        "SELECT sku, name, price_cents, stock FROM products WHERE name LIKE ? ORDER BY name",
        (f"%{text}%",),
    ).fetchall()
    return [Product(*row) for row in rows]


def reduce_stock(conn: sqlite3.Connection, sku: str, quantity: int) -> None:
    """Take `quantity` items out of stock. Raises ValueError if there are not enough."""
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    with conn:
        cursor = conn.execute(
            "UPDATE products SET stock = stock - ? WHERE sku = ? AND stock >= ?",
            (quantity, sku, quantity),
        )
    if cursor.rowcount == 0:
        raise ValueError(f"Not enough stock for {sku!r}")
