"""Product path-scope matching and feature-flag gating for derived-knowledge runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import yaml

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.settings.utils import get_from_env

from .. import feature_flags
from ..feature_flags import DERIVED_KNOWLEDGE_FLAG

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
    raw = get_from_env(FACTS_REPOSITORY_ENV, optional=True)
    if not raw or not raw.strip():
        return None
    return raw.strip()


def is_derived_knowledge_enabled(
    team: Team | object | None,
    *,
    facts_repository: str | None = None,
) -> bool:
    if team is None:
        return False
    resolved_repo = facts_repository if facts_repository is not None else facts_repository_from_env()
    if not resolved_repo or not resolved_repo.strip():
        return False
    return feature_flags.team_flag_state(DERIVED_KNOWLEDGE_FLAG, team) is True  # type: ignore[arg-type]


def parse_registered_product(slug: str, raw_yaml: str) -> RegisteredProduct:
    loaded = yaml.safe_load(raw_yaml)
    if not isinstance(loaded, dict):
        raise ValueError(f"Product YAML for {slug!r} must be a mapping.")
    raw_prefixes = loaded.get("repo_prefixes")
    repo_prefixes: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_prefixes, dict):
        for repo_key, paths in raw_prefixes.items():
            if isinstance(paths, list):
                repo_prefixes[str(repo_key)] = tuple(str(p) for p in paths)
    docs_raw = loaded.get("docs_roots")
    docs_roots = tuple(str(r) for r in docs_raw) if isinstance(docs_raw, list) else ("contents/docs",)
    seams_raw = loaded.get("required_seams")
    seams = tuple(str(s) for s in seams_raw) if isinstance(seams_raw, list) else ()
    excl_raw = loaded.get("excluded_patterns")
    excluded = tuple(str(e) for e in excl_raw) if isinstance(excl_raw, list) else ()
    return RegisteredProduct(
        slug=str(loaded.get("product") or slug),
        prefix=str(loaded.get("prefix") or "FACT"),
        docs_roots=docs_roots,
        repo_prefixes=repo_prefixes,
        required_seams=seams,
        excluded_patterns=excluded,
    )


def is_path_in_product_scope(
    repository: str,
    path: str,
    product: RegisteredProduct,
) -> bool:
    norm_path = path.lstrip("/")
    short_repo = repository.rsplit("/", 1)[-1]
    for key, prefixes in product.repo_prefixes.items():
        if key.lower() in (repository.lower(), short_repo.lower()):
            if any(norm_path == pref or norm_path.startswith(pref) for pref in prefixes):
                return True
    return False


def match_registered_product(
    repository: str,
    changed_paths: Sequence[str],
    products: Sequence[RegisteredProduct],
) -> RegisteredProduct | None:
    for product in products:
        if any(is_path_in_product_scope(repository, path, product) for path in changed_paths):
            return product
    return None
