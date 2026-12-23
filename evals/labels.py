"""evals/labels.yaml as validated models (7.2). Format: see the comments at the top of labels.yaml.

Loaded with yaml.safe_load only (plain data, never Python objects).
"""

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from reviewer.state import Category, Severity

LABELS_PATH = Path(__file__).parent / "labels.yaml"
EvalSet = Literal["tuned", "held_out"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Expected(_Model):
    """A planted bug, or an also_acceptable finding."""

    file: str = Field(min_length=1)
    line: int = Field(ge=1)
    category: Category
    severity: Severity
    description: str = Field(min_length=1)
    expected_source: str = Field(min_length=1)


class LabeledPR(_Model):
    pr: int = Field(ge=1)
    set: EvalSet
    branch: str = Field(min_length=1)
    title: str = Field(min_length=1)
    head_sha: str = Field(pattern=r"^[0-9a-f]{7,40}$")
    ci: Literal["success", "failure"]
    bugs: list[Expected]
    also_acceptable: list[Expected]


class Labels(_Model):
    repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")
    base: str = Field(min_length=1)
    prs: list[LabeledPR] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_pr_numbers(self) -> "Labels":
        numbers = [p.pr for p in self.prs]
        if len(numbers) != len(set(numbers)):
            raise ValueError("PR numbers must be unique")
        return self

    @property
    def owner(self) -> str:
        return self.repo.split("/")[0]

    @property
    def name(self) -> str:
        return self.repo.split("/")[1]


def load_labels(path: Path = LABELS_PATH) -> Labels:
    """Read and validate labels.yaml. Raises ValueError (pydantic's ValidationError) if it is not valid."""
    return Labels.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def labels_sha256(path: Path = LABELS_PATH) -> str:
    """The labels file's hash, saved with every run so a result always says which labels it was made with."""
    return hashlib.sha256(path.read_bytes()).hexdigest()
