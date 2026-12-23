"""Showing untrusted text (D14) safely: in the terminal (safe) and, from 6.3, on GitHub (see reviewer.publisher)."""

import unicodedata


def safe(text: str, keep_newlines: bool = False) -> str:
    """Show control and format characters (Unicode Cc/Cf, e.g. ESC, bidi overrides) as escapes."""
    out = []
    for char in text:
        if (char == "\n" and keep_newlines) or unicodedata.category(char) not in ("Cc", "Cf"):
            out.append(char)
        else:
            out.append(char.encode("unicode_escape").decode("ascii"))
    return "".join(out)
