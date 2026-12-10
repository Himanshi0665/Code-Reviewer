# Sample project (test fixture)

A tiny "shop" with **planted issues**, used to test the analyzer functions.

**This code is never run.** It is only read by static analysis (bandit, ruff, `ast`).
pytest does not collect anything in `tests/fixtures/` (see `norecursedirs` in `pyproject.toml`).

## Files
| File | Contents |
|---|---|
| `db.py` | `find_user(conn, name)`: looks up a user with SQL |
| `client.py` | `fetch_price(url)`: gets a price over HTTP |
| `pricing.py` | `apply_discount(price, percent)`, `final_price(url, percent)` |
| `tests/test_pricing.py` | tests for `apply_discount` |

## Planted issues (static analysis)
Line numbers were confirmed by running bandit and ruff on this folder.

| # | File | Line | Tool | Rule ID | Issue |
|---|---|---|---|---|---|
| 1 | `db.py` | 8 | bandit | B608 | SQL query built with an f-string (SQL injection) |
| 2 | `client.py` | 10 | bandit | B113 | `requests.get` without a timeout |
| 3 | `client.py` | 3 | ruff | F401 | `os` imported but unused |
| 4 | `client.py` | 13 | ruff | E722 | Bare `except:` hides every error (missing error handling) |

**Incidental, not planted:** bandit also reports `B101` (use of `assert`) at
`tests/test_pricing.py` lines 5 and 9. This is normal in pytest tests.

## Structure (for `ast`-based tools)
| Fact | Detail |
|---|---|
| Function calling others | `final_price` (`pricing.py`, line 11) calls `fetch_price` (line 13) and `apply_discount` (line 14) |
| Cross-file call | `fetch_price` is defined in `client.py` and called in `pricing.py` line 13 |
| Function **with** tests | `apply_discount` (referenced in `tests/test_pricing.py`) |
| Functions **without** tests | `find_user`, `fetch_price`, `final_price` |

If you change any file here, re-run bandit and ruff and update the line numbers above.
