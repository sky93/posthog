"""Register storage, monotonic code allocation, retirement, and completeness logic."""

from __future__ import annotations

import re
import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .types import (
    Claim,
    ClaimState,
    Fact,
    FactState,
    FactsValidationError,
    Pin,
    ProductScopeConfig,
    RetiredTombstone,
    SeamFact,
    StagedClaimBinding,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactRetirement,
    StagedFactsChange,
    StagedFilePatch,
    VerifiedQuoteEntry,
)

CODE_RE = re.compile(r"^([A-Z0-9]+)-([A-Z0-9]+)-([A-Z0-9]+)-(\d+)$")
CLAIM_NUM_RE = re.compile(r"^CLM-([A-Za-z0-9_-]+)-(\d+)$")
COMMENT_SKIP_RE = re.compile(
    r"\b(?:skip(?:ped|s)?(?:\s+gracefully)?|ignor(?:ed|es)|no-op|does\s+not\s+fail|instead\s+of\s+failing)\b",
    re.IGNORECASE,
)
EXEC_THROW_RE = re.compile(r"\b(?:throw\s+(?:new\s+)?\w*Error|raise\s+\w+|status\s*>=\s*400)\b")
COMMENT_OR_DESC_LINE_RE = re.compile(r"^\s*(?://|#|/\*|\*|description\s*:|['\"]description['\"]\s*:)")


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


def resolve_facts_root(facts_dir: Path) -> Path:
    if (facts_dir / "products").is_dir() or (facts_dir / "repos.yml").is_file():
        return facts_dir
    nested = facts_dir / "facts"
    if nested.is_dir():
        return nested
    return facts_dir


def _staged_runs_dir(facts_root: Path, product: str) -> Path:
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    git_dir = repo_root / ".git"
    base = git_dir if git_dir.is_dir() else facts_root
    return base / "facts-runs" / product


def parse_fact_code(code: str) -> tuple[str, str, str, int]:
    match = CODE_RE.match(code.strip())
    if match is None:
        raise FactsValidationError(f"Invalid fact code format: {code!r}")
    return match.group(1), match.group(2), match.group(3), int(match.group(4))


def _pin_from_dict(raw: dict[str, object]) -> Pin:
    start_raw = raw.get("startLine", raw.get("start_line"))
    end_raw = raw.get("endLine", raw.get("end_line"))
    return Pin(
        repo=str(raw["repo"]),
        path=str(raw["path"]),
        symbol=str(raw["symbol"]),
        commit=str(raw.get("commit") or ""),
        md5=str(raw.get("md5") or ""),
        quote=str(raw.get("quote") or ""),
        start_line=int(start_raw) if isinstance(start_raw, int) else None,
        end_line=int(end_raw) if isinstance(end_raw, int) else None,
    )


def pin_to_dict(pin: Pin) -> dict[str, object]:
    payload: dict[str, object] = {
        "repo": pin.repo,
        "path": pin.path,
        "symbol": pin.symbol,
        "commit": pin.commit,
        "md5": pin.md5,
        "quote": pin.quote,
    }
    if pin.start_line is not None:
        payload["startLine"] = pin.start_line
    if pin.end_line is not None:
        payload["endLine"] = pin.end_line
    return payload


def _fact_from_dict(raw: dict[str, object]) -> Fact:
    pins_raw = raw.get("pins")
    pins = (
        tuple(_pin_from_dict(item) for item in pins_raw if isinstance(item, dict)) if isinstance(pins_raw, list) else ()
    )
    prev_pins_raw = raw.get("prevPins", raw.get("prev_pins"))
    prev_pins = (
        tuple(_pin_from_dict(item) for item in prev_pins_raw if isinstance(item, dict))
        if isinstance(prev_pins_raw, list)
        else ()
    )
    prev_state_raw = raw.get("prevState", raw.get("prev_state"))
    flag_raw = raw.get("flag")
    run_id_raw = raw.get("runId", raw.get("run_id"))
    prev_summary_raw = raw.get("prevSummary", raw.get("prev_summary"))
    replaced_by_raw = raw.get("replacedBy", raw.get("replaced_by"))
    retire_reason_raw = raw.get("retireReason", raw.get("retire_reason"))
    return Fact(
        code=str(raw["code"]),
        state=FactState(str(raw.get("state") or "fresh")),
        surface=str(raw.get("surface") or "api").lower(),
        summary=str(raw.get("summary") or ""),
        pins=pins,
        flag=str(flag_raw) if isinstance(flag_raw, str) and flag_raw else None,
        kind=str(raw.get("kind") or "behavior"),
        run_id=str(run_id_raw) if isinstance(run_id_raw, str) and run_id_raw else None,
        prev_state=FactState(str(prev_state_raw)) if isinstance(prev_state_raw, str) and prev_state_raw else None,
        prev_summary=str(prev_summary_raw) if isinstance(prev_summary_raw, str) else None,
        prev_pins=prev_pins,
        replaced_by=str(replaced_by_raw) if isinstance(replaced_by_raw, str) and replaced_by_raw else None,
        retire_reason=str(retire_reason_raw) if isinstance(retire_reason_raw, str) else None,
        internal_execution=bool(raw.get("internalExecution", raw.get("internal_execution", False))),
    )


def _fact_to_dict(fact: Fact) -> dict[str, object]:
    row: dict[str, object] = {
        "code": fact.code,
        "state": fact.state.value,
        "surface": fact.surface.lower(),
        "kind": fact.kind,
        "summary": fact.summary,
        "flag": fact.flag,
        "pins": [pin_to_dict(pin) for pin in fact.pins],
    }
    if fact.run_id is not None:
        row["runId"] = fact.run_id
    if fact.prev_state is not None:
        row["prevState"] = fact.prev_state.value
    if fact.prev_summary is not None:
        row["prevSummary"] = fact.prev_summary
    if fact.prev_pins:
        row["prevPins"] = [pin_to_dict(pin) for pin in fact.prev_pins]
    if fact.replaced_by is not None:
        row["replacedBy"] = fact.replaced_by
    if fact.retire_reason is not None:
        row["retireReason"] = fact.retire_reason
    if fact.internal_execution:
        row["internalExecution"] = True
    return row


def _load_scope_config(facts_root: Path, product: str) -> tuple[ProductScopeConfig | None, int | None]:
    prod_file = facts_root / "products" / f"{product}.yml"
    if not prod_file.is_file():
        return None, None
    loaded = yaml.safe_load(prod_file.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        return None, None
    raw_prefixes = loaded.get("repo_prefixes")
    repo_prefixes: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_prefixes, dict):
        for repo_key, paths in raw_prefixes.items():
            if isinstance(paths, list):
                repo_prefixes[str(repo_key)] = tuple(str(p) for p in paths)
    docs_roots_raw = loaded.get("docs_roots")
    docs_roots = tuple(str(r) for r in docs_roots_raw) if isinstance(docs_roots_raw, list) else ("contents/docs",)
    seams_raw = loaded.get("required_seams")
    seams = tuple(str(s) for s in seams_raw) if isinstance(seams_raw, list) else ()
    excl_raw = loaded.get("excluded_patterns", loaded.get("exclusions"))
    excluded: list[str] = []
    if isinstance(excl_raw, list):
        for item in excl_raw:
            if isinstance(item, str):
                excluded.append(item)
            elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
                excluded.append(str(item["pattern"]))
    raw_width = loaded.get("code_width")
    explicit_width = int(raw_width) if isinstance(raw_width, int) else None
    cfg = ProductScopeConfig(
        product=str(loaded.get("product") or product),
        prefix=str(loaded.get("prefix") or "FACT"),
        claim_prefix=str(loaded.get("claim_prefix") or product),
        docs_roots=docs_roots,
        repo_prefixes=repo_prefixes,
        required_seams=seams,
        excluded_patterns=tuple(excluded),
    )
    return cfg, explicit_width


def _load_retired_map(codes_data: dict[str, object]) -> dict[str, RetiredTombstone]:
    retired: dict[str, RetiredTombstone] = {}
    raw_leaves = codes_data.get("retiredLeaves")
    if isinstance(raw_leaves, dict):
        for code_key, info in raw_leaves.items():
            code = str(code_key)
            if not isinstance(info, dict):
                continue
            repl = info.get("replacedBy")
            run_id = info.get("runId")
            retired[code] = RetiredTombstone(
                code=code,
                surface=str(info.get("surface") or "api").lower(),
                kind=str(info.get("kind") or "behavior"),
                summary=str(info.get("summary") or ""),
                reason=str(info.get("reason") or ""),
                retired_at=str(info.get("retiredAt") or ""),
                replaced_by=str(repl) if isinstance(repl, str) and repl else None,
                run_id=str(run_id) if isinstance(run_id, str) and run_id else None,
            )
    return retired


def _load_claims_from_docsmap(docsmap_path: Path) -> dict[str, Claim]:
    claims: dict[str, Claim] = {}
    if not docsmap_path.is_file():
        return claims
    raw_map = json.loads(docsmap_path.read_text(encoding="utf-8"))
    pages = raw_map.get("pages") if isinstance(raw_map, dict) else None
    if not isinstance(pages, dict):
        return claims
    for page_path, page_obj in pages.items():
        pieces = page_obj.get("pieces") if isinstance(page_obj, dict) else None
        if not isinstance(pieces, list):
            continue
        for piece in pieces:
            if not isinstance(piece, dict) or not piece.get("claimId"):
                continue
            cid = str(piece["claimId"])
            line_num = int(piece.get("line") or 1)
            end_raw = piece.get("endLine")
            facts_raw = piece.get("facts")
            cross_raw = piece.get("crossFacts")
            prose_raw = piece.get("proseRef")
            pending_raw = piece.get("pendingRunId")
            prev_raw = piece.get("prevState")
            reason_raw = piece.get("reason")
            claims[cid] = Claim(
                claim_id=cid,
                page=str(page_path),
                line=line_num,
                end_line=int(end_raw) if isinstance(end_raw, int) else line_num,
                state=ClaimState(str(piece.get("state") or "fresh")),
                text=str(piece.get("text") or ""),
                codes=tuple(str(c) for c in facts_raw) if isinstance(facts_raw, list) else (),
                cross_codes=tuple(str(c) for c in cross_raw) if isinstance(cross_raw, list) else (),
                prose_ref=str(prose_raw) if isinstance(prose_raw, str) and prose_raw else None,
                pending_run_id=str(pending_raw) if isinstance(pending_raw, str) and pending_raw else None,
                prev_state=ClaimState(str(prev_raw)) if isinstance(prev_raw, str) and prev_raw else None,
                heading_path=str(piece.get("headingPath") or ""),
                reason=str(reason_raw) if isinstance(reason_raw, str) else None,
            )
    return claims


def _load_seams(facts_root: Path) -> dict[str, tuple[SeamFact, ...]]:
    seams_dir = facts_root / "seams"
    seams: dict[str, tuple[SeamFact, ...]] = {}
    if not seams_dir.is_dir():
        return seams
    for seam_file in sorted(seams_dir.glob("*/facts.json")):
        seam_slug = seam_file.parent.name
        raw = json.loads(seam_file.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            continue
        items: list[SeamFact] = []
        for entry in raw:
            if not isinstance(entry, dict) or not entry.get("code"):
                continue
            items.append(
                SeamFact(
                    product=str(entry.get("product") or seam_slug),
                    code=str(entry["code"]),
                    summary=str(entry.get("summary") or entry.get("claim") or ""),
                    surface=str(entry.get("surface") or "api").lower(),
                    repo=str(entry.get("repo") or ""),
                    path=str(entry.get("path") or ""),
                    symbol=str(entry.get("symbol") or ""),
                )
            )
        seams[seam_slug] = tuple(items)
    return seams


def _infer_code_width(explicit_width: int | None, all_codes: list[str]) -> int:
    if explicit_width is not None:
        return explicit_width
    widths: list[int] = []
    for code in all_codes:
        match = CODE_RE.match(code)
        if match is not None:
            widths.append(len(match.group(4)))
    return max(widths) if widths else 4


def load_register(facts_dir: Path, product: str) -> FactsRegister:
    facts_root = resolve_facts_root(facts_dir)
    product_dir = facts_root / product
    if not product_dir.is_dir():
        raise FactsValidationError(f"Unknown product register directory: {product_dir}")

    scope_cfg, explicit_width = _load_scope_config(facts_root, product)
    repos_file = facts_root / "repos.yml"
    repos_raw = yaml.safe_load(repos_file.read_text(encoding="utf-8")) if repos_file.is_file() else {}
    repos: dict[str, str] = {}
    code_ref_hash: str | None = None
    if isinstance(repos_raw, dict):
        for k, v in repos_raw.items():
            if k == "codeReferencedHash":
                code_ref_hash = str(v) if isinstance(v, str) and v else None
            elif isinstance(v, str):
                repos[str(k)] = v

    codes_file = product_dir / "codes.yml"
    codes_raw = yaml.safe_load(codes_file.read_text(encoding="utf-8")) if codes_file.is_file() else {}
    codes_dict = codes_raw if isinstance(codes_raw, dict) else {}
    prefix = str(codes_dict.get("prefix") or (scope_cfg.prefix if scope_cfg else "FACT"))
    raw_struct = codes_dict.get("codes")
    structural_codes = [str(c) for c in raw_struct] if isinstance(raw_struct, list) else []
    retired = _load_retired_map(codes_dict)

    facts: dict[str, Fact] = {}
    shards_dir = product_dir / "facts"
    if shards_dir.is_dir():
        for shard in sorted(shards_dir.glob("*.jsonl")):
            for line in shard.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and parsed.get("code"):
                    fact = _fact_from_dict(parsed)
                    facts[fact.code] = fact

    claims = _load_claims_from_docsmap(product_dir / "docsmap.json")
    seams = _load_seams(facts_root)

    staged_runs: dict[str, StagedFactsChange] = {}
    runs_dir = _staged_runs_dir(facts_root, product)
    if runs_dir.is_dir():
        for run_file in sorted(runs_dir.glob("*.json")):
            staged = load_staged_change(run_file)
            staged_runs[staged.run_id] = staged

    code_width = _infer_code_width(explicit_width, [*facts.keys(), *retired.keys()])
    return FactsRegister(
        product=product,
        prefix=prefix,
        claim_prefix=scope_cfg.claim_prefix if scope_cfg and scope_cfg.claim_prefix else product,
        code_width=code_width,
        repos=repos,
        code_referenced_hash=code_ref_hash,
        structural_codes=structural_codes,
        facts=facts,
        retired=retired,
        claims=claims,
        seams=seams,
        staged_runs=staged_runs,
        scope=scope_cfg,
    )


def save_register(facts_dir: Path, register: FactsRegister) -> None:
    facts_root = resolve_facts_root(facts_dir)
    product_dir = facts_root / register.product
    shards_dir = product_dir / "facts"
    shards_dir.mkdir(parents=True, exist_ok=True)

    repos_out: dict[str, object] = dict(register.repos)
    repos_out["codeReferencedHash"] = register.code_referenced_hash
    (facts_root / "repos.yml").write_text(yaml.safe_dump(repos_out, sort_keys=False), encoding="utf-8")

    retired_leaves: dict[str, dict[str, object]] = {}
    for code in sorted(register.retired):
        tomb = register.retired[code]
        tomb_entry: dict[str, object] = {
            "surface": tomb.surface,
            "kind": tomb.kind,
            "summary": tomb.summary,
            "reason": tomb.reason,
            "retiredAt": tomb.retired_at,
        }
        if tomb.replaced_by is not None:
            tomb_entry["replacedBy"] = tomb.replaced_by
        if tomb.run_id is not None:
            tomb_entry["runId"] = tomb.run_id
        retired_leaves[code] = tomb_entry

    codes_out = {
        "prefix": register.prefix,
        "codes": list(register.structural_codes),
        "leafCodes": sorted(register.facts.keys()),
        "retired": {},
        "retiredLeaves": retired_leaves,
    }
    (product_dir / "codes.yml").write_text(yaml.safe_dump(codes_out, sort_keys=False), encoding="utf-8")

    by_surface: dict[str, list[Fact]] = {}
    for code in sorted(register.facts):
        fact = register.facts[code]
        by_surface.setdefault(fact.surface.lower(), []).append(fact)

    existing_shards = {p.stem: p for p in shards_dir.glob("*.jsonl")}
    for surf, shard_path in existing_shards.items():
        if surf not in by_surface:
            shard_path.unlink()
    for surf, surf_facts in sorted(by_surface.items()):
        lines = [json.dumps(_fact_to_dict(f)) for f in surf_facts]
        (shards_dir / f"{surf}.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    pages_out: dict[str, dict[str, list[dict[str, object]]]] = {}
    sorted_claims = sorted(register.claims.values(), key=lambda c: (c.page, c.line, c.claim_id))
    for claim in sorted_claims:
        piece_dict: dict[str, object] = {
            "claimId": claim.claim_id,
            "line": claim.line,
            "endLine": claim.end_line if claim.end_line is not None else claim.line,
            "state": claim.state.value,
            "text": claim.text,
            "headingPath": claim.heading_path,
            "facts": list(claim.codes),
            "crossFacts": list(claim.cross_codes),
        }
        if claim.prose_ref is not None:
            piece_dict["proseRef"] = claim.prose_ref
        if claim.pending_run_id is not None:
            piece_dict["pendingRunId"] = claim.pending_run_id
        if claim.prev_state is not None:
            piece_dict["prevState"] = claim.prev_state.value
        if claim.reason is not None:
            piece_dict["reason"] = claim.reason
        pages_out.setdefault(claim.page, {"pieces": []})["pieces"].append(piece_dict)

    docsmap_out = {"product": register.product, "pages": pages_out}
    (product_dir / "docsmap.json").write_text(json.dumps(docsmap_out, indent=2) + "\n", encoding="utf-8")

    runs_dir = _staged_runs_dir(facts_root, register.product)
    if register.staged_runs:
        runs_dir.mkdir(parents=True, exist_ok=True)
        for run_id, staged in sorted(register.staged_runs.items()):
            dump_staged_change(staged, runs_dir / f"{run_id}.json")


def mint_fact_code(
    register: FactsRegister,
    surface: str,
    *,
    kind: str = "F",
    width: int | None = None,
) -> str:
    surf_up = surface.strip().upper()
    kind_up = kind.strip().upper()
    if not surf_up or not kind_up:
        raise FactsValidationError("Surface and kind must be non-empty when minting a fact code.")
    hi = 0
    seen_width = width or register.code_width
    for existing in (*register.facts.keys(), *register.retired.keys()):
        match = CODE_RE.match(existing)
        if match is None:
            continue
        pref, s_part, k_part, digits = match.groups()
        if pref == register.prefix and s_part == surf_up and k_part == kind_up:
            hi = max(hi, int(digits))
            if width is None:
                seen_width = max(seen_width, len(digits))
    return f"{register.prefix}-{surf_up}-{kind_up}-{hi + 1:0{seen_width}d}"


def mint_claim_id(register: FactsRegister) -> str:
    slug = register.claim_prefix or register.product
    hi = 0
    for cid in register.claims:
        match = CLAIM_NUM_RE.match(cid)
        if match is not None and match.group(1) == slug:
            hi = max(hi, int(match.group(2)))
    return f"CLM-{slug}-{hi + 1:03d}"


def retire_fact_code(
    register: FactsRegister,
    code: str,
    *,
    reason: str,
    retired_at: str,
    replaced_by: str | None = None,
    run_id: str | None = None,
) -> tuple[RetiredTombstone, tuple[str, ...]]:
    fact = register.facts.get(code)
    if fact is None:
        raise FactsValidationError(f"Fact {code} is not live in register {register.product}.")
    if not reason.strip():
        raise FactsValidationError("Retirement reason must be non-empty.")
    if replaced_by is not None and replaced_by not in register.facts:
        raise FactsValidationError(f"Replacement code {replaced_by} does not exist in live/proposed facts.")

    del register.facts[code]
    tombstone = RetiredTombstone(
        code=code,
        surface=fact.surface,
        kind=fact.kind,
        summary=fact.summary,
        reason=reason.strip(),
        retired_at=retired_at,
        replaced_by=replaced_by,
        run_id=run_id,
    )
    register.retired[code] = tombstone

    unbound_claims: list[str] = []
    for cid, claim in list(register.claims.items()):
        if code not in claim.codes:
            continue
        remaining = tuple(c for c in claim.codes if c != code)
        next_state = ClaimState.UNBOUND if not remaining and claim.prose_ref is None else claim.state
        if next_state == ClaimState.UNBOUND:
            unbound_claims.append(cid)
        register.claims[cid] = Claim(
            claim_id=claim.claim_id,
            page=claim.page,
            line=claim.line,
            end_line=claim.end_line,
            state=next_state,
            text=claim.text,
            codes=remaining,
            cross_codes=claim.cross_codes,
            prose_ref=claim.prose_ref,
            pending_run_id=claim.pending_run_id,
            prev_state=claim.state,
            heading_path=claim.heading_path,
            reason=claim.reason,
        )
    return tombstone, tuple(unbound_claims)


def validate_register_completeness(
    register: FactsRegister,
    *,
    docs_dir: Path | None = None,
) -> CompletenessReport:
    errors: list[str] = []
    warnings: list[str] = []

    overlap = sorted(set(register.facts) & set(register.retired))
    for code in overlap:
        errors.append(f"Code {code} is both live and retired.")

    seam_codes = {sf.code for items in register.seams.values() for sf in items}
    for tomb in register.retired.values():
        if tomb.replaced_by is not None and tomb.replaced_by not in register.facts:
            errors.append(f"Tombstone {tomb.code} references missing replacement {tomb.replaced_by}.")

    for claim in register.claims.values():
        for code in claim.codes:
            if code in register.retired:
                errors.append(f"Claim {claim.claim_id} references retired fact {code}.")
            elif code not in register.facts:
                errors.append(f"Claim {claim.claim_id} references unknown fact {code}.")
        if seam_codes:
            for cross in claim.cross_codes:
                if cross not in seam_codes:
                    errors.append(f"Claim {claim.claim_id} references unknown seam fact {cross}.")
        if docs_dir is not None and not (docs_dir / claim.page).is_file():
            errors.append(f"Claim {claim.claim_id} points to missing page {claim.page}.")

    return CompletenessReport(ok=not errors, errors=tuple(errors), warnings=tuple(warnings))


def detect_code_comment_conflict(
    summary: str,
    quote: str,
    slice_text: str,
) -> str | None:
    if not COMMENT_SKIP_RE.search(summary) and not COMMENT_SKIP_RE.search(quote):
        return None
    if not COMMENT_OR_DESC_LINE_RE.search(quote):
        return None
    executable_lines = [line for line in slice_text.splitlines() if not COMMENT_OR_DESC_LINE_RE.search(line)]
    if EXEC_THROW_RE.search("\n".join(executable_lines)):
        return (
            "code-comment-conflict: executable control flow raises/throws while cited comment/description claims skip."
        )
    return None


def dump_staged_change(change: StagedFactsChange, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": change.version,
        "product": change.product,
        "run_id": change.run_id,
        "base_sha": change.base_sha,
        "source_repository": change.source_repository,
        "source_commit_sha": change.source_commit_sha,
        "branch_outcome": change.branch_outcome,
        "summary": {
            "bumped_pins": change.bumped_pins,
            "updated_facts": [e.code for e in change.updating],
            "retired_facts": [r.code for r in change.retired],
            "minted_facts": [p.code for p in change.proposed],
        },
        "verified_quotes": [
            {"code": q.code, "repo": q.repo, "path": q.path, "quote": q.quote} for q in change.verified_quotes
        ],
        "staged": {
            "proposed": [
                {
                    "code": p.code,
                    "surface": p.surface,
                    "summary": p.summary,
                    "flag": p.flag,
                    "pins": [pin_to_dict(pin) for pin in p.pins],
                }
                for p in change.proposed
            ],
            "updating": [
                {
                    "code": e.code,
                    "prevState": e.prev_state.value,
                    "prevSummary": e.prev_summary,
                    "prevPins": [pin_to_dict(pin) for pin in e.prev_pins],
                    "summary": e.summary,
                    "pins": [pin_to_dict(pin) for pin in e.pins],
                    "affectedClaims": list(e.affected_claims),
                }
                for e in change.updating
            ],
            "retired": [
                {
                    "code": r.code,
                    "prevState": r.prev_state.value,
                    "reason": r.reason,
                    "replacedBy": r.replaced_by,
                    "unboundClaims": list(r.unbound_claims),
                }
                for r in change.retired
            ],
            "bindings": [
                {
                    "claimId": b.claim_id,
                    "page": b.page,
                    "line": b.line,
                    "prevState": b.prev_state.value,
                    "prevCodes": list(b.prev_codes),
                    "codes": list(b.codes),
                    "proseRef": b.prose_ref,
                    "text": b.text,
                    "existedBeforeRun": b.existed_before_run,
                }
                for b in change.bindings
            ],
            "contradicted_claims": list(change.contradicted_claims),
        },
        "files": [
            {
                "path": f.path,
                "status": f.status,
                "content_b64": f.content_b64,
                "patch": f.patch,
            }
            for f in change.files
        ],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _parse_staged_proposals(items: object) -> tuple[StagedFactProposal, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedFactProposal] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        pins_raw = raw.get("pins")
        pins = tuple(_pin_from_dict(p) for p in pins_raw if isinstance(p, dict)) if isinstance(pins_raw, list) else ()
        flag = raw.get("flag")
        out.append(
            StagedFactProposal(
                code=str(raw["code"]),
                surface=str(raw.get("surface") or "api"),
                summary=str(raw.get("summary") or ""),
                pins=pins,
                flag=str(flag) if isinstance(flag, str) and flag else None,
            )
        )
    return tuple(out)


def _parse_staged_edits(items: object) -> tuple[StagedFactEdit, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedFactEdit] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        prev_pins_raw = raw.get("prevPins")
        pins_raw = raw.get("pins")
        aff_raw = raw.get("affectedClaims")
        out.append(
            StagedFactEdit(
                code=str(raw["code"]),
                prev_state=FactState(str(raw.get("prevState") or "stale")),
                prev_summary=str(raw.get("prevSummary") or ""),
                prev_pins=(
                    tuple(_pin_from_dict(p) for p in prev_pins_raw if isinstance(p, dict))
                    if isinstance(prev_pins_raw, list)
                    else ()
                ),
                summary=str(raw.get("summary") or ""),
                pins=(
                    tuple(_pin_from_dict(p) for p in pins_raw if isinstance(p, dict))
                    if isinstance(pins_raw, list)
                    else ()
                ),
                affected_claims=tuple(str(c) for c in aff_raw) if isinstance(aff_raw, list) else (),
            )
        )
    return tuple(out)


def _parse_staged_retirements(items: object) -> tuple[StagedFactRetirement, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedFactRetirement] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        repl = raw.get("replacedBy")
        unb = raw.get("unboundClaims")
        out.append(
            StagedFactRetirement(
                code=str(raw["code"]),
                prev_state=FactState(str(raw.get("prevState") or "gone")),
                reason=str(raw.get("reason") or ""),
                replaced_by=str(repl) if isinstance(repl, str) and repl else None,
                unbound_claims=tuple(str(c) for c in unb) if isinstance(unb, list) else (),
            )
        )
    return tuple(out)


def _parse_staged_bindings(items: object) -> tuple[StagedClaimBinding, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedClaimBinding] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        prev_codes = raw.get("prevCodes")
        codes = raw.get("codes")
        prose = raw.get("proseRef")
        out.append(
            StagedClaimBinding(
                claim_id=str(raw["claimId"]),
                page=str(raw.get("page") or ""),
                line=int(raw.get("line") or 1),
                prev_state=ClaimState(str(raw.get("prevState") or "unbound")),
                prev_codes=tuple(str(c) for c in prev_codes) if isinstance(prev_codes, list) else (),
                codes=tuple(str(c) for c in codes) if isinstance(codes, list) else (),
                prose_ref=str(prose) if isinstance(prose, str) and prose else None,
                text=str(raw.get("text") or ""),
                existed_before_run=bool(raw.get("existedBeforeRun", False)),
            )
        )
    return tuple(out)


def load_staged_change(path: Path) -> StagedFactsChange:
    if not path.is_file():
        raise FactsValidationError(f"Staged change file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as err:
        raise FactsValidationError(f"Malformed staged JSON at {path}: {err}") from err
    if not isinstance(raw, dict):
        raise FactsValidationError("Staged change root must be a JSON object.")

    staged_sec = raw.get("staged")
    staged = staged_sec if isinstance(staged_sec, dict) else raw
    summary = raw.get("summary")
    bumped_pins = int(summary.get("bumped_pins") or 0) if isinstance(summary, dict) else 0

    quotes_raw = raw.get("verified_quotes")
    quotes = (
        tuple(
            VerifiedQuoteEntry(
                code=str(q["code"]),
                repo=str(q["repo"]),
                path=str(q["path"]),
                quote=str(q["quote"]),
            )
            for q in quotes_raw
            if isinstance(q, dict) and "code" in q
        )
        if isinstance(quotes_raw, list)
        else ()
    )
    files_raw = raw.get("files")
    files = (
        tuple(
            StagedFilePatch(
                path=str(f["path"]),
                status=str(f.get("status") or "modified"),
                content_b64=str(f.get("content_b64") or ""),
                patch=str(f.get("patch") or ""),
            )
            for f in files_raw
            if isinstance(f, dict) and "path" in f
        )
        if isinstance(files_raw, list)
        else ()
    )
    contradicted_raw = staged.get("contradicted_claims")
    src_repo = raw.get("source_repository")
    src_sha = raw.get("source_commit_sha")
    return StagedFactsChange(
        version=int(raw.get("version") or 1),
        product=str(raw.get("product") or ""),
        run_id=str(raw.get("run_id") or ""),
        base_sha=str(raw.get("base_sha") or ""),
        source_repository=str(src_repo) if isinstance(src_repo, str) and src_repo else None,
        source_commit_sha=str(src_sha) if isinstance(src_sha, str) and src_sha else None,
        branch_outcome=str(raw.get("branch_outcome") or "facts_and_docs"),
        proposed=_parse_staged_proposals(staged.get("proposed")),
        updating=_parse_staged_edits(staged.get("updating")),
        retired=_parse_staged_retirements(staged.get("retired")),
        bindings=_parse_staged_bindings(staged.get("bindings")),
        contradicted_claims=(tuple(str(c) for c in contradicted_raw) if isinstance(contradicted_raw, list) else ()),
        bumped_pins=bumped_pins,
        verified_quotes=quotes,
        files=files,
    )
