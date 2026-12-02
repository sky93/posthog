"""Server-side validation and monotonic code guard for untrusted `facts-change.json` artifacts."""

from __future__ import annotations

import re
import json
import base64
import binascii
from collections.abc import Mapping

import yaml

from posthog.dataclasses import frozen

from .docs_pages import (
    PatchMismatch,
    ancestor_directories,
    changed_file_entry,
    changed_file_status,
    decoded_text,
    is_editable_base_mode,
)
from .server_commit import DIRECTORY_MODE, BaseEntry, BaseTree
from .writer_change import has_colliding_paths, is_unsafe_path

FACTS_CHANGE_ARTIFACT_NAME = "facts-change.json"
MAX_FACTS_CHANGE_BYTES = 25 * 1024 * 1024
MAX_FACTS_FILE_BYTES = 8 * 1024 * 1024
MAX_FACTS_CHANGED_FILES = 32

PROTECTED_FACTS_ROOT_FILES = frozenset({"tool.yml", "codes.yml", "docsmap.json", "reach.json"})
VALID_BRANCH_OUTCOMES = frozenset({"pin_bump", "facts_only", "facts_and_docs"})
LEAF_CODE_RE = re.compile(r"^([A-Z0-9]+)-([A-Z0-9]+)-([A-Z0-9]+)-(\d+)$")
STRUCT_CODE_RE = re.compile(r"^([A-Z0-9]+)-([A-Z0-9]+)-(\d+)$")


class FactsChangeRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@frozen
class FactsVerifiedQuote:
    code: str
    repo: str
    path: str
    quote: str


@frozen
class FactsChangeSummary:
    bumped_pins: int = 0
    updated_facts: tuple[str, ...] = ()
    retired_facts: tuple[str, ...] = ()
    minted_facts: tuple[str, ...] = ()


@frozen
class FactsChangeManifest:
    version: int
    product: str
    base_sha: str
    source_repository: str | None
    source_commit_sha: str | None
    branch_outcome: str
    summary: FactsChangeSummary
    verified_quotes: tuple[FactsVerifiedQuote, ...]
    written: Mapping[str, bytes]
    deleted: frozenset[str]
    patches: Mapping[str, str]
    run_id: str | None = None
    raw_staged_json: bytes | None = None

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(self.written) | self.deleted


class _UniqueKeySafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.YAMLError(f"Duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _strict_yaml_load(text: str) -> object:
    try:
        return yaml.load(text, Loader=_UniqueKeySafeLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as err:
        raise FactsChangeRefused("invalid_facts_schema") from err


def facts_change_artifact(artifacts: list) -> dict | None:
    candidates = [
        artifact
        for artifact in artifacts
        if isinstance(artifact, dict)
        and artifact.get("name") == FACTS_CHANGE_ARTIFACT_NAME
        and artifact.get("type") == "output"
        and artifact.get("source") == "agent_output"
        and isinstance(artifact.get("storage_path"), str)
        and not artifact.get("dismissed_at")
    ]
    return max(candidates, key=lambda artifact: str(artifact.get("uploaded_at", "")), default=None)


def _decode_b64_file(raw_b64: object) -> bytes:
    if not isinstance(raw_b64, str):
        raise FactsChangeRefused("manifest_unreadable")
    try:
        decoded = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as err:
        raise FactsChangeRefused("manifest_unreadable") from err
    if len(decoded) > MAX_FACTS_FILE_BYTES:
        raise FactsChangeRefused("change_too_large")
    return decoded


def _parse_summary(raw_summary: object) -> FactsChangeSummary:
    if not isinstance(raw_summary, dict):
        return FactsChangeSummary()
    upd = raw_summary.get("updated_facts")
    ret = raw_summary.get("retired_facts")
    mnt = raw_summary.get("minted_facts")
    return FactsChangeSummary(
        bumped_pins=int(raw_summary.get("bumped_pins") or 0),
        updated_facts=tuple(str(c) for c in upd) if isinstance(upd, list) else (),
        retired_facts=tuple(str(c) for c in ret) if isinstance(ret, list) else (),
        minted_facts=tuple(str(c) for c in mnt) if isinstance(mnt, list) else (),
    )


def _parse_quotes(raw_quotes: object) -> tuple[FactsVerifiedQuote, ...]:
    if not isinstance(raw_quotes, list):
        return ()
    quotes: list[FactsVerifiedQuote] = []
    for item in raw_quotes:
        if (
            isinstance(item, dict)
            and isinstance(item.get("code"), str)
            and isinstance(item.get("repo"), str)
            and isinstance(item.get("path"), str)
            and isinstance(item.get("quote"), str)
        ):
            quotes.append(
                FactsVerifiedQuote(
                    code=item["code"],
                    repo=item["repo"],
                    path=item["path"],
                    quote=item["quote"],
                )
            )
    return tuple(quotes)


def parse_facts_change(raw: bytes) -> FactsChangeManifest:
    if len(raw) > MAX_FACTS_CHANGE_BYTES:
        raise FactsChangeRefused("change_too_large")
    try:
        manifest = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as err:
        raise FactsChangeRefused("manifest_unreadable") from err
    if not isinstance(manifest, dict):
        raise FactsChangeRefused("manifest_unreadable")

    outcome = manifest.get("branch_outcome")
    product = manifest.get("product")
    base_sha = manifest.get("base_sha")
    files_raw = manifest.get("files")
    if (
        not isinstance(outcome, str)
        or outcome not in VALID_BRANCH_OUTCOMES
        or not isinstance(product, str)
        or not product
        or not isinstance(base_sha, str)
        or not isinstance(files_raw, list)
    ):
        raise FactsChangeRefused("manifest_unreadable")
    if len(files_raw) > MAX_FACTS_CHANGED_FILES:
        raise FactsChangeRefused("too_many_changed_files")

    written: dict[str, bytes] = {}
    deleted: set[str] = set()
    patches: dict[str, str] = {}
    listed_paths: list[str] = []

    for entry in files_raw:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise FactsChangeRefused("manifest_unreadable")
        path = entry["path"]
        if is_unsafe_path(path):
            raise FactsChangeRefused("disallowed_facts_path")
        listed_paths.append(path)
        status = str(entry.get("status") or "modified")
        if status == "deleted":
            deleted.add(path)
        elif status in ("added", "modified"):
            written[path] = _decode_b64_file(entry.get("content_b64"))
            patch_val = entry.get("patch")
            if isinstance(patch_val, str):
                patches[path] = patch_val
        else:
            raise FactsChangeRefused("manifest_unreadable")

    if has_colliding_paths(listed_paths):
        raise FactsChangeRefused("disallowed_facts_path")

    src_repo = manifest.get("source_repository")
    src_sha = manifest.get("source_commit_sha")
    run_id = manifest.get("run_id")
    return FactsChangeManifest(
        version=int(manifest.get("version") or 1),
        product=product,
        base_sha=base_sha,
        source_repository=str(src_repo) if isinstance(src_repo, str) else None,
        source_commit_sha=str(src_sha) if isinstance(src_sha, str) else None,
        branch_outcome=outcome,
        summary=_parse_summary(manifest.get("summary")),
        verified_quotes=_parse_quotes(manifest.get("verified_quotes")),
        written=written,
        deleted=frozenset(deleted),
        patches=patches,
        run_id=str(run_id) if isinstance(run_id, str) else None,
        raw_staged_json=raw if "staged" in manifest else None,
    )


def _is_absent_or_dir(entry: BaseEntry | None) -> bool:
    return entry is None or entry.mode == DIRECTORY_MODE


def _validate_file_schemas(expected_product: str, head_by_path: dict[str, str]) -> None:
    prefix = f"facts/{expected_product}/"
    for path, text in head_by_path.items():
        rel = path[len(prefix) :]
        if rel in ("tool.yml", "codes.yml") or (rel.startswith("chapters/") and rel.endswith(".yml")):
            parsed = _strict_yaml_load(text)
            if not isinstance(parsed, dict):
                raise FactsChangeRefused("invalid_facts_schema")
        elif rel in ("docsmap.json", "reach.json"):
            try:
                parsed_json = json.loads(text)
            except ValueError as err:
                raise FactsChangeRefused("invalid_facts_schema") from err
            if not isinstance(parsed_json, dict):
                raise FactsChangeRefused("invalid_facts_schema")
        elif rel.startswith("facts/") and rel.endswith(".jsonl"):
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError as err:
                    raise FactsChangeRefused("invalid_facts_schema") from err
                if not isinstance(row, dict) or not isinstance(row.get("code"), str):
                    raise FactsChangeRefused("invalid_facts_schema")


def _extract_codes_sets(
    codes_dict: dict[object, object],
) -> tuple[set[str], dict[str, dict[object, object]]]:
    struct_raw = codes_dict.get("codes")
    leaves_raw = codes_dict.get("leafCodes")
    ret_struct = codes_dict.get("retired")
    ret_leaves = codes_dict.get("retiredLeaves")
    if not isinstance(struct_raw, list) or not isinstance(leaves_raw, list):
        raise FactsChangeRefused("invalid_facts_schema")
    if not isinstance(ret_struct, dict) or not isinstance(ret_leaves, dict):
        raise FactsChangeRefused("invalid_facts_schema")

    live = {str(c) for c in [*struct_raw, *leaves_raw]}
    all_retired: dict[str, dict[object, object]] = {}
    for k, v in (*ret_struct.items(), *ret_leaves.items()):
        if not isinstance(v, dict):
            raise FactsChangeRefused("invalid_facts_schema")
        all_retired[str(k)] = v
    return live, all_retired


def _code_namespace_and_num(code: str, expected_prefix: str) -> tuple[str, int]:
    leaf = LEAF_CODE_RE.match(code)
    if leaf is not None:
        pref, surf, kind, digits = leaf.groups()
        if pref != expected_prefix:
            raise FactsChangeRefused("non_monotonic_code_mint")
        return f"{pref}-{surf}-{kind}", int(digits)
    struct = STRUCT_CODE_RE.match(code)
    if struct is not None:
        pref, kind, digits = struct.groups()
        if pref != expected_prefix:
            raise FactsChangeRefused("non_monotonic_code_mint")
        return f"{pref}-{kind}", int(digits)
    raise FactsChangeRefused("non_monotonic_code_mint")


def _guard_codes_invariants(
    base_codes_text: str | None,
    head_codes_text: str | None,
    product_prefix: str,
) -> set[str]:
    base_obj = _strict_yaml_load(base_codes_text) if base_codes_text else None
    head_src = head_codes_text if head_codes_text is not None else base_codes_text
    head_obj = _strict_yaml_load(head_src) if head_src else None
    if not isinstance(head_obj, dict):
        return set()

    head_live, head_retired = _extract_codes_sets(head_obj)
    if head_live & set(head_retired):
        raise FactsChangeRefused("code_resurrected")

    if not isinstance(base_obj, dict):
        return head_live

    base_live, base_retired = _extract_codes_sets(base_obj)
    if head_live & set(base_retired):
        raise FactsChangeRefused("code_resurrected")
    if not (set(base_retired) <= set(head_retired)):
        raise FactsChangeRefused("code_resurrected")

    for code, base_tomb in base_retired.items():
        head_tomb = head_retired[code]
        for immutable_key in ("retiredAt", "surface", "kind"):
            if base_tomb.get(immutable_key) != head_tomb.get(immutable_key):
                raise FactsChangeRefused("code_resurrected")

    dropped_live = base_live - head_live
    newly_retired = set(head_retired) - set(base_retired)
    if not (dropped_live <= newly_retired):
        raise FactsChangeRefused("silent_code_drop")
    for code in dropped_live:
        tomb = head_retired[code]
        reason = tomb.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise FactsChangeRefused("silent_code_drop")
        repl = tomb.get("replacedBy")
        if repl is not None and (not isinstance(repl, str) or repl not in head_live):
            raise FactsChangeRefused("dangling_fact_reference")

    max_by_ns: dict[str, int] = {}
    for existing in base_live | set(base_retired):
        ns, num = _code_namespace_and_num(existing, product_prefix)
        max_by_ns[ns] = max(max_by_ns.get(ns, 0), num)

    for minted in sorted(head_live - base_live):
        ns, num = _code_namespace_and_num(minted, product_prefix)
        if num <= max_by_ns.get(ns, 0):
            raise FactsChangeRefused("non_monotonic_code_mint")

    return head_live


def _guard_referential_integrity(
    docsmap_text: str | None,
    head_live: set[str],
    seam_codes: frozenset[str],
) -> None:
    if not docsmap_text or not head_live:
        return
    parsed = json.loads(docsmap_text)
    pages = parsed.get("pages") if isinstance(parsed, dict) else None
    if not isinstance(pages, dict):
        return
    for page_obj in pages.values():
        pieces = page_obj.get("pieces") if isinstance(page_obj, dict) else None
        if not isinstance(pieces, list):
            continue
        for piece in pieces:
            if not isinstance(piece, dict):
                continue
            for code in piece.get("facts") or []:
                if str(code) not in head_live:
                    raise FactsChangeRefused("dangling_fact_reference")
            if seam_codes:
                for cross in piece.get("crossFacts") or []:
                    if str(cross) not in seam_codes:
                        raise FactsChangeRefused("dangling_fact_reference")


def guard_facts_change(
    manifest: FactsChangeManifest,
    *,
    expected_product: str,
    product_prefix: str,
    tree: BaseTree,
    seam_codes: frozenset[str] = frozenset(),
    has_writer_change: bool = False,
) -> list[dict]:
    if manifest.product != expected_product:
        raise FactsChangeRefused("disallowed_facts_path")

    allowed_prefix = f"facts/{expected_product}/"
    for path in manifest.paths:
        if is_unsafe_path(path) or not path.startswith(allowed_prefix):
            raise FactsChangeRefused("disallowed_facts_path")

    for root_name in PROTECTED_FACTS_ROOT_FILES:
        if f"{allowed_prefix}{root_name}" in manifest.deleted:
            raise FactsChangeRefused("protected_facts_root_deleted")

    if manifest.branch_outcome == "facts_and_docs" and not has_writer_change:
        raise FactsChangeRefused("manifest_outcome_mismatch")
    if manifest.branch_outcome in ("pin_bump", "facts_only") and has_writer_change:
        raise FactsChangeRefused("manifest_outcome_mismatch")

    ancestors = {d for path in manifest.paths for d in ancestor_directories(path) if d}
    if any(not _is_absent_or_dir(tree.entries.get(d)) for d in ancestors):
        raise FactsChangeRefused("disallowed_facts_path")

    head_by_path: dict[str, str] = {}
    for path, raw_bytes in manifest.written.items():
        text = decoded_text(raw_bytes)
        if text is None:
            raise FactsChangeRefused("facts_patch_mismatch")
        head_by_path[path] = text

    changed_files: list[dict] = []
    for path in sorted(manifest.paths):
        base_entry = tree.entries.get(path)
        if not is_editable_base_mode(None if base_entry is None else base_entry.mode):
            raise FactsChangeRefused("disallowed_facts_path")
        if base_entry is None and path in manifest.deleted:
            raise FactsChangeRefused("facts_patch_mismatch")
        base_text = tree.texts.get(path) if base_entry is not None else ""
        head_text = head_by_path.get(path, "")
        status = changed_file_status(is_in_base=base_entry is not None, is_deleted=path in manifest.deleted)
        try:
            changed_files.append(changed_file_entry(path, status, base_text, head_text, manifest.patches.get(path)))
        except PatchMismatch as mismatch:
            raise FactsChangeRefused("facts_patch_mismatch") from mismatch

    _validate_file_schemas(expected_product, head_by_path)

    codes_rel = f"{allowed_prefix}codes.yml"
    head_live = _guard_codes_invariants(
        tree.texts.get(codes_rel),
        head_by_path.get(codes_rel),
        product_prefix,
    )

    docsmap_rel = f"{allowed_prefix}docsmap.json"
    docsmap_effective = head_by_path.get(docsmap_rel, tree.texts.get(docsmap_rel))
    _guard_referential_integrity(docsmap_effective, head_live, seam_codes)

    return changed_files
