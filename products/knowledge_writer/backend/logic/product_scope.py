"""Product path-scope matching and feature-flag gating for derived-knowledge runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from posthog.dataclasses import frozen
from posthog.models.team import Team

DERIVED_KNOWLEDGE_FLAG = "knowledge-writer-derived-knowledge"
FACTS_REPOSITORY_ENV = "KNOWLEDGE_WRITER_FACTS_REPOSITORY"


@frozen
class RegisteredProduct:
    slug: str
    prefix: str
    docs_roots: tuple[str, ...]
    repo_prefixes: Mapping[str, tuple[str, ...]]
    required_seams: tuple[str, ...] = ()
    excluded_patterns: tuple[str, ...] = ()


def facts_repository_from_env() -> str | None:
    raise NotImplementedError


def is_derived_knowledge_enabled(
    team: Team | None,
    *,
    facts_repository: str | None = None,
) -> bool:
    raise NotImplementedError


def parse_registered_product(slug: str, raw_yaml: str) -> RegisteredProduct:
    raise NotImplementedError


def is_path_in_product_scope(
    repository: str,
    path: str,
    product: RegisteredProduct,
) -> bool:
    raise NotImplementedError


def match_registered_product(
    repository: str,
    changed_paths: Sequence[str],
    products: Sequence[RegisteredProduct],
) -> RegisteredProduct | None:
    raise NotImplementedError
