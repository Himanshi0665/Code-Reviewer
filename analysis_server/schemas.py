"""Pydantic models for analyzer inputs and outputs.

Each analyzer adds its own model when it is built (one sub-phase at a time).
"""

from pydantic import BaseModel, Field


class ReadCodeResult(BaseModel):
    """Lines read from a file by read_code(). Line numbers start at 1; both ends included."""

    file: str = Field(description="Path relative to the repository, as given by the caller")
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0, description="Last line returned (0 only for an empty file)")
    total_lines: int = Field(ge=0, description="Number of lines in the whole file")
    content: str = Field(description="The text of lines start_line..end_line")
    truncated: bool = Field(description="True if the request was cut to the max-lines limit")
