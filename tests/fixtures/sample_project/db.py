"""Database helpers for the sample shop."""

import sqlite3


def find_user(conn: sqlite3.Connection, name: str):
    """Return the user row with this name, or None."""
    query = f"SELECT id, name, email FROM users WHERE name = '{name}'"
    return conn.execute(query).fetchone()
