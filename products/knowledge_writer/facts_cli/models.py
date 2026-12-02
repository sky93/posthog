"""Register storage, monotonic code allocation, retirement, and completeness contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .types import Claim, Fact, ProductScopeConfig, RetiredTombstone, SeamFact, StagedFactsChange


@dataclass
class FactsRegister:
    product: str
    prefix: str
    claim_prefix: str = ""
    code_width: int = 4
    repos: dict[str, str] = field(default_factory=dict)
    code_referenced_hash: str | None = None
    structural_codes: list[str] = field(default_factory=list)
    facts: dict[str, Fact] = field(default_factory=dict)
    retired: dict[str, RetiredTombstone] = field(default_factory=dict)
    claims: dict[str, Claim] = field(default_factory=dict)
    seams: dict[str, tuple[SeamFact, ...]] = field(default_factory=dict)
    staged_runs: dict[str, StagedFactsChange] = field(default_factory=dict)
    scope: ProductScopeConfig | None = None


@dataclass(frozen=True)
class CompletenessReport:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def load_register(facts_dir: Path, product: str) -> FactsRegister:
    raise NotImplementedError


def save_register(facts_dir: Path, register: FactsRegister) -> None:
    raise NotImplementedError


def parse_fact_code(code: str) -> tuple[str, str, str, int]:
    raise NotImplementedError


def mint_fact_code(
    register: FactsRegister,
    surface: str,
    *,
    kind: str = "F",
    width: int | None = None,
) -> str:
    raise NotImplementedError


def mint_claim_id(register: FactsRegister) -> str:
    raise NotImplementedError


def retire_fact_code(
    register: FactsRegister,
    code: str,
    *,
    reason: str,
    retired_at: str,
    replaced_by: str | None = None,
    run_id: str | None = None,
) -> tuple[RetiredTombstone, tuple[str, ...]]:
    raise NotImplementedError


def validate_register_completeness(
    register: FactsRegister,
    *,
    docs_dir: Path | None = None,
) -> CompletenessReport:
    raise NotImplementedError


def detect_code_comment_conflict(
    summary: str,
    quote: str,
    slice_text: str,
) -> str | None:
    raise NotImplementedError


def load_staged_change(path: Path) -> StagedFactsChange:
    raise NotImplementedError


def dump_staged_change(change: StagedFactsChange, path: Path) -> None:
    raise NotImplementedError
