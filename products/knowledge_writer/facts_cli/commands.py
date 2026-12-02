"""Command handlers implementing the 11 `facts` CLI subcommands."""

from __future__ import annotations

import re
from pathlib import Path

from .models import (
    FactsRegister,
    detect_code_comment_conflict,
    dump_staged_change,
    load_register,
    load_staged_change,
    mint_claim_id,
    mint_fact_code,
    resolve_facts_root,
    retire_fact_code,
    save_register,
)
from .tools import (
    FactsSearchIndex,
    classify_pin,
    compute_impact,
    inspect_feature_flag_gate,
    is_excluded_source_path,
    is_internal_execution_path,
    reconcile_human_mdx,
    slice_symbol,
    split_mdx,
)
from .types import (
    BindBatchOutput,
    BindDraftInput,
    BindInput,
    BindOutput,
    CheckAction,
    CheckClaimsDelta,
    CheckFactRef,
    CheckFactsDelta,
    CheckInput,
    CheckOutput,
    Claim,
    ClaimState,
    EditBatchOutput,
    EditDraftInput,
    EditInput,
    EditOutput,
    ExportInput,
    ExportOutput,
    Fact,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    GroomBatchOutput,
    GroomInput,
    GroomOutput,
    ImpactInput,
    ImpactOutput,
    JudgeInput,
    JudgeOutput,
    Pin,
    PinDeltaKind,
    PinSpec,
    ProposeBatchOutput,
    ProposeDraftInput,
    ProposeInput,
    ProposeOutput,
    QueryInput,
    QueryMatch,
    QueryOutput,
    RetiredTombstone,
    RetireInput,
    RetireOutput,
    SettleClaimTransition,
    SettleFactTransition,
    SettleInput,
    SettleOutcome,
    SettleOutput,
    StagedClaimBinding,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactRetirement,
    StagedFactsChange,
    VerdictKind,
    VerifiedQuoteEntry,
)

DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")


def _source_dir_for_repo(workspace: FactsWorkspace, repo: str) -> Path | None:
    if repo in workspace.source_dirs:
        return workspace.source_dirs[repo]
    short = repo.rsplit("/", 1)[-1]
    if short in workspace.source_dirs:
        return workspace.source_dirs[short]
    return workspace.source_dirs.get("default")


def _is_docs_repo(repo: str) -> bool:
    norm = repo.lower().strip()
    return norm in ("posthog.com", "posthog-com") or norm.endswith("/posthog.com")


def _is_path_in_scope(repo: str, path: str, register: FactsRegister) -> bool:
    if register.scope is None or not register.scope.repo_prefixes:
        return True
    short_repo = repo.rsplit("/", 1)[-1]
    prefixes = register.scope.repo_prefixes.get(repo) or register.scope.repo_prefixes.get(short_repo)
    if not prefixes:
        return True
    norm = path.lstrip("/")
    return any(norm == pref or norm.startswith(pref) for pref in prefixes)


def _parse_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    for line in diff_text.splitlines():
        match = DIFF_HEADER_RE.match(line.strip())
        if match is not None:
            for grp in (match.group(1), match.group(2)):
                if grp != "/dev/null" and grp not in paths:
                    paths.append(grp)
    return paths


def _collect_repo_files(source_dir: Path | None) -> dict[str, str]:
    if source_dir is None or not source_dir.is_dir():
        return {}
    collected: dict[str, str] = {}
    for file_path in source_dir.rglob("*"):
        if not file_path.is_file() or ".git" in file_path.parts:
            continue
        rel = file_path.relative_to(source_dir).as_posix()
        try:
            collected[rel] = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
    return collected


def _check_docs_repository(
    workspace: FactsWorkspace,
    register: FactsRegister,
    repo: str,
    commit: str,
) -> CheckOutput:
    by_page: dict[str, list[Claim]] = {}
    for claim in register.claims.values():
        by_page.setdefault(claim.page, []).append(claim)

    unverified_human: list[str] = []
    for page, page_claims in sorted(by_page.items()):
        mdx_path = workspace.docs_dir / page
        next_pieces = split_mdx(page, mdx_path.read_text(encoding="utf-8")) if mdx_path.is_file() else ()
        rec = reconcile_human_mdx(page_claims, next_pieces, docs_commit=commit)
        for retired_id in rec.retired_claim_ids:
            register.claims.pop(retired_id, None)
        for updated_claim in rec.reconciled_claims:
            register.claims[updated_claim.claim_id] = updated_claim
            if updated_claim.state == ClaimState.UNVERIFIED_HUMAN:
                unverified_human.append(updated_claim.claim_id)

    register.repos[repo] = commit
    save_register(workspace.facts_dir, register)
    action = CheckAction.TRIAGE if unverified_human else CheckAction.NOOP
    return CheckOutput(
        action=action,
        tip_bumped=0,
        facts=CheckFactsDelta(),
        claims=CheckClaimsDelta(stale=(), unverified_human=tuple(unverified_human)),
        unmapped_files=(),
    )


def _mark_claims_stale_for_fact(register: FactsRegister, fact_code: str, stale_ids: list[str]) -> None:
    for cid, claim in list(register.claims.items()):
        if fact_code not in claim.codes:
            continue
        if claim.state == ClaimState.FRESH:
            register.claims[cid] = Claim(
                claim_id=claim.claim_id,
                page=claim.page,
                line=claim.line,
                end_line=claim.end_line,
                state=ClaimState.STALE,
                text=claim.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
                prose_ref=claim.prose_ref,
                pending_run_id=claim.pending_run_id,
                prev_state=ClaimState.FRESH,
                heading_path=claim.heading_path,
                reason=claim.reason,
            )
        if register.claims[cid].state == ClaimState.STALE and cid not in stale_ids:
            stale_ids.append(cid)


def _evaluate_fact_pins(
    register: FactsRegister,
    fact: Fact,
    *,
    short_repo: str,
    commit: str,
    touched_set: set[str],
    has_diff: bool,
    source_dir: Path | None,
    repo_files: dict[str, str],
) -> tuple[int, tuple[PinDeltaKind, CheckFactRef] | None]:
    bumped = 0
    new_pins: list[Pin] = []
    worst_kind: PinDeltaKind | None = None
    worst_ref: CheckFactRef | None = None

    for pin in fact.pins:
        pin_short = pin.repo.rsplit("/", 1)[-1]
        if pin_short != short_repo or (has_diff and pin.path not in touched_set):
            new_pins.append(pin)
            continue
        file_path = source_dir / pin.path if source_dir is not None else None
        file_text = file_path.read_text(encoding="utf-8") if file_path and file_path.is_file() else None
        cls = classify_pin(pin, head_commit=commit, file_text=file_text, repo_files=repo_files)
        ref = CheckFactRef(code=fact.code, repo=pin.repo, path=pin.path, symbol=pin.symbol)
        if cls.kind == PinDeltaKind.SAME and cls.updated_pin is not None:
            if pin.commit != commit:
                bumped += 1
            new_pins.append(cls.updated_pin)
        elif cls.kind == PinDeltaKind.RELOCATED and cls.updated_pin is not None:
            new_pins.append(cls.updated_pin)
            worst_kind = worst_kind or PinDeltaKind.RELOCATED
            worst_ref = worst_ref or CheckFactRef(
                code=fact.code,
                repo=pin.repo,
                path=cls.updated_pin.path,
                symbol=pin.symbol,
            )
        else:
            new_pins.append(pin)
            worst_kind = cls.kind
            worst_ref = ref

    next_state = fact.state
    if worst_kind == PinDeltaKind.RECHECK:
        next_state = FactState.RECHECK
    elif worst_kind == PinDeltaKind.STALE:
        next_state = FactState.STALE
    elif worst_kind == PinDeltaKind.GONE:
        next_state = FactState.GONE
    elif worst_kind == PinDeltaKind.RELOCATED:
        next_state = FactState.FRESH

    register.facts[fact.code] = Fact(
        code=fact.code,
        state=next_state,
        surface=fact.surface,
        summary=fact.summary,
        pins=tuple(new_pins),
        flag=fact.flag,
        kind=fact.kind,
        run_id=fact.run_id,
        prev_state=fact.state if next_state != fact.state else fact.prev_state,
        prev_summary=fact.prev_summary,
        prev_pins=fact.prev_pins,
        replaced_by=fact.replaced_by,
        retire_reason=fact.retire_reason,
        internal_execution=fact.internal_execution,
    )
    delta_pair = (worst_kind, worst_ref) if worst_kind is not None and worst_ref is not None else None
    return bumped, delta_pair


def cmd_check(workspace: FactsWorkspace, payload: CheckInput) -> CheckOutput:
    register = load_register(workspace.facts_dir, payload.product)
    repo = payload.repo or "posthog"
    commit = payload.commit or register.repos.get(repo, "HEAD")

    if _is_docs_repo(repo):
        return _check_docs_repository(workspace, register, repo, commit)

    diff_text = payload.diff_path.read_text(encoding="utf-8") if payload.diff_path is not None else ""
    diff_paths = _parse_diff_paths(diff_text)
    excl_patterns = register.scope.excluded_patterns if register.scope else ()

    if diff_paths:
        scoped_paths = [p for p in diff_paths if _is_path_in_scope(repo, p, register)]
        active_paths = [p for p in scoped_paths if not is_excluded_source_path(repo, p, excl_patterns)]
        if not active_paths:
            return CheckOutput(
                action=CheckAction.NOOP,
                tip_bumped=0,
                facts=CheckFactsDelta(),
                claims=CheckClaimsDelta(),
            )
        if inspect_feature_flag_gate(payload.title, diff_text).is_deferred_unreleased:
            return CheckOutput(
                action=CheckAction.NOOP,
                tip_bumped=0,
                facts=CheckFactsDelta(),
                claims=CheckClaimsDelta(),
            )
    else:
        active_paths = []

    source_dir = _source_dir_for_repo(workspace, repo)
    repo_files = _collect_repo_files(source_dir)
    short_repo = repo.rsplit("/", 1)[-1]
    touched_set = set(active_paths)

    recheck_refs: list[CheckFactRef] = []
    stale_refs: list[CheckFactRef] = []
    gone_refs: list[CheckFactRef] = []
    relocated_refs: list[CheckFactRef] = []
    stale_claims: list[str] = []
    tip_bumped = 0

    for code in sorted(register.facts):
        fact = register.facts[code]
        if fact.state in (FactState.RETIRED, FactState.PROPOSED):
            continue
        bumped, delta_pair = _evaluate_fact_pins(
            register,
            fact,
            short_repo=short_repo,
            commit=commit,
            touched_set=touched_set,
            has_diff=bool(diff_paths),
            source_dir=source_dir,
            repo_files=repo_files,
        )
        tip_bumped += bumped
        if delta_pair is None:
            continue
        kind, ref = delta_pair
        if kind == PinDeltaKind.RECHECK:
            recheck_refs.append(ref)
            _mark_claims_stale_for_fact(register, code, stale_claims)
        elif kind == PinDeltaKind.STALE:
            stale_refs.append(ref)
            _mark_claims_stale_for_fact(register, code, stale_claims)
        elif kind == PinDeltaKind.GONE:
            gone_refs.append(ref)
            _mark_claims_stale_for_fact(register, code, stale_claims)
        elif kind == PinDeltaKind.RELOCATED:
            relocated_refs.append(ref)

    pinned_paths = {
        pin.path for f in register.facts.values() for pin in f.pins if pin.repo.rsplit("/", 1)[-1] == short_repo
    }
    unmapped = tuple(
        p for p in active_paths if p not in pinned_paths and source_dir is not None and (source_dir / p).is_file()
    )

    if recheck_refs or stale_refs or gone_refs or stale_claims or unmapped:
        action = CheckAction.TRIAGE
    elif tip_bumped > 0 or relocated_refs:
        action = CheckAction.TIP_BUMP_ONLY
    else:
        action = CheckAction.NOOP

    register.repos[short_repo] = commit
    save_register(workspace.facts_dir, register)
    return CheckOutput(
        action=action,
        tip_bumped=tip_bumped,
        facts=CheckFactsDelta(
            recheck=tuple(recheck_refs),
            stale=tuple(stale_refs),
            gone=tuple(gone_refs),
            relocated=tuple(relocated_refs),
        ),
        claims=CheckClaimsDelta(stale=tuple(stale_claims), unverified_human=()),
        unmapped_files=unmapped,
    )


def cmd_query(workspace: FactsWorkspace, payload: QueryInput) -> QueryOutput:
    register = load_register(workspace.facts_dir, payload.product)
    index = FactsSearchIndex.from_register(register)
    try:
        hits = index.search(
            payload.text,
            surfaces=payload.surfaces,
            states=payload.states,
            limit=payload.limit,
        )
    finally:
        index.close()
    matches = tuple(
        QueryMatch(
            code=f.code,
            state=f.state,
            surface=f.surface,
            summary=f.summary,
            flag=f.flag,
            pins=f.pins,
        )
        for f in hits
    )
    return QueryOutput(matches=matches)


def cmd_impact(workspace: FactsWorkspace, payload: ImpactInput) -> ImpactOutput:
    register = load_register(workspace.facts_dir, payload.product)
    return compute_impact(register, payload.codes)


def _try_promote_recheck_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    code: str,
) -> bool:
    fact = register.facts.get(code)
    if fact is None or fact.state != FactState.RECHECK:
        return False
    still_dirty = any(
        code in c.codes and c.state in (ClaimState.STALE, ClaimState.CONTRADICTED) for c in register.claims.values()
    )
    if still_dirty:
        return False

    refreshed_pins: list[Pin] = []
    for pin in fact.pins:
        s_dir = _source_dir_for_repo(workspace, pin.repo)
        f_path = s_dir / pin.path if s_dir is not None else None
        if f_path is None or not f_path.is_file():
            return False
        sliced = slice_symbol(pin.repo, pin.path, f_path.read_text(encoding="utf-8"), pin.symbol)
        if sliced is None or pin.quote not in sliced.text:
            return False
        head_sha = register.repos.get(pin.repo.rsplit("/", 1)[-1], pin.commit)
        refreshed_pins.append(
            Pin(
                repo=pin.repo,
                path=pin.path,
                symbol=pin.symbol,
                commit=head_sha,
                md5=sliced.md5,
                quote=pin.quote,
                start_line=sliced.start_line,
                end_line=sliced.end_line,
            )
        )
    register.facts[code] = Fact(
        code=fact.code,
        state=FactState.FRESH,
        surface=fact.surface,
        summary=fact.summary,
        pins=tuple(refreshed_pins),
        flag=fact.flag,
        kind=fact.kind,
        internal_execution=fact.internal_execution,
    )
    return True


def cmd_judge(workspace: FactsWorkspace, payload: JudgeInput) -> JudgeOutput:
    register = load_register(workspace.facts_dir, payload.product)
    claim = register.claims.get(payload.claim_id)
    if claim is None:
        raise FactsValidationError(f"Unknown claim ID: {payload.claim_id}")
    if not payload.reason.strip():
        raise FactsValidationError("Judge reason must be non-empty.")

    prev_state = claim.state
    next_state = ClaimState.FRESH if payload.verdict == VerdictKind.CLEAR else ClaimState.CONTRADICTED
    register.claims[payload.claim_id] = Claim(
        claim_id=claim.claim_id,
        page=claim.page,
        line=claim.line,
        end_line=claim.end_line,
        state=next_state,
        text=claim.text,
        codes=claim.codes,
        cross_codes=claim.cross_codes,
        prose_ref=claim.prose_ref,
        pending_run_id=claim.pending_run_id,
        prev_state=prev_state,
        heading_path=claim.heading_path,
        reason=payload.reason.strip(),
    )

    refreshed: list[str] = []
    if payload.verdict == VerdictKind.CLEAR:
        for code in claim.codes:
            if _try_promote_recheck_fact(workspace, register, code):
                refreshed.append(code)

    save_register(workspace.facts_dir, register)
    return JudgeOutput(
        claim_id=claim.claim_id,
        page=claim.page,
        prev_state=prev_state,
        state=next_state,
        refreshed_facts=tuple(refreshed),
        reason=payload.reason.strip(),
    )


def cmd_groom(workspace: FactsWorkspace, payload: GroomInput) -> GroomOutput | GroomBatchOutput:
    register = load_register(workspace.facts_dir, payload.product)
    if not payload.verdicts:
        raise FactsValidationError("At least one groom verdict is required.")

    outputs: list[GroomOutput] = []
    for item in payload.verdicts:
        claim = register.claims.get(item.claim_id)
        if claim is None:
            raise FactsValidationError(f"Unknown claim ID: {item.claim_id}")
        if not item.reason.strip():
            raise FactsValidationError("Groom reason must be non-empty.")
        prev_state = claim.state
        next_state = ClaimState.FRESH if item.verdict == VerdictKind.CLEAR else ClaimState.CONTRADICTED
        register.claims[item.claim_id] = Claim(
            claim_id=claim.claim_id,
            page=claim.page,
            line=claim.line,
            end_line=claim.end_line,
            state=next_state,
            text=claim.text,
            codes=claim.codes,
            cross_codes=claim.cross_codes,
            prose_ref=claim.prose_ref,
            pending_run_id=claim.pending_run_id,
            prev_state=prev_state,
            heading_path=claim.heading_path,
            reason=item.reason.strip(),
        )
        outputs.append(
            GroomOutput(
                claim_id=claim.claim_id,
                page=claim.page,
                prev_state=prev_state,
                state=next_state,
                reason=item.reason.strip(),
            )
        )

    save_register(workspace.facts_dir, register)
    if payload.batch:
        return GroomBatchOutput(verdicts=tuple(outputs))
    return outputs[0]


def _ensure_staged_run(register: FactsRegister, run_id: str) -> StagedFactsChange:
    existing = register.staged_runs.get(run_id)
    if existing is not None:
        return existing
    created = StagedFactsChange(
        version=1,
        product=register.product,
        run_id=run_id,
        source_repository="PostHog/posthog",
        source_commit_sha=register.repos.get("posthog"),
    )
    register.staged_runs[run_id] = created
    return created


def _verify_pin_specs(
    workspace: FactsWorkspace,
    register: FactsRegister,
    summary: str,
    specs: tuple[PinSpec, ...],
) -> tuple[Pin, ...]:
    if not specs:
        raise FactsValidationError("At least one --pin and --quote is required.")
    verified: list[Pin] = []
    for spec in specs:
        if not spec.quote.strip():
            raise FactsValidationError(f"Empty --quote for pin {spec.repo}:{spec.path}#{spec.symbol}")
        s_dir = _source_dir_for_repo(workspace, spec.repo)
        f_path = s_dir / spec.path if s_dir is not None else None
        if f_path is None or not f_path.is_file():
            raise FactsValidationError(f"Pinned source file not found at HEAD: {spec.path}")
        raw_text = f_path.read_text(encoding="utf-8")
        sliced = slice_symbol(spec.repo, spec.path, raw_text, spec.symbol)
        if sliced is None:
            raise FactsValidationError(f"Pinned symbol {spec.symbol!r} not found in {spec.path}")
        if spec.quote not in sliced.text:
            raise FactsValidationError(f"Quote {spec.quote!r} not found verbatim inside {spec.path}#{spec.symbol}")
        conflict = detect_code_comment_conflict(summary, spec.quote, sliced.text)
        if conflict is not None:
            raise FactsValidationError(conflict)
        short_repo = spec.repo.rsplit("/", 1)[-1]
        commit = register.repos.get(short_repo, "HEAD")
        verified.append(
            Pin(
                repo=spec.repo,
                path=spec.path,
                symbol=spec.symbol,
                commit=commit,
                md5=sliced.md5,
                quote=spec.quote,
                start_line=sliced.start_line,
                end_line=sliced.end_line,
            )
        )
    return tuple(verified)


def _propose_single_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    run_id: str,
    draft: ProposeDraftInput,
) -> ProposeOutput:
    verified_pins = _verify_pin_specs(workspace, register, draft.summary, draft.pins)
    code = mint_fact_code(register, draft.surface)
    first_pin = verified_pins[0]
    fact = Fact(
        code=code,
        state=FactState.PROPOSED,
        surface=draft.surface.lower(),
        summary=draft.summary.strip(),
        pins=verified_pins,
        flag=draft.flag,
        run_id=run_id,
        internal_execution=is_internal_execution_path(first_pin.repo, first_pin.path),
    )
    register.facts[code] = fact

    cur = _ensure_staged_run(register, run_id)
    proposal = StagedFactProposal(
        code=code,
        surface=fact.surface,
        summary=fact.summary,
        pins=verified_pins,
        flag=draft.flag,
    )
    register.staged_runs[run_id] = StagedFactsChange(
        version=cur.version,
        product=cur.product,
        run_id=run_id,
        base_sha=cur.base_sha,
        source_repository=cur.source_repository,
        source_commit_sha=cur.source_commit_sha,
        branch_outcome=cur.branch_outcome,
        proposed=(*[p for p in cur.proposed if p.code != code], proposal),
        updating=cur.updating,
        retired=cur.retired,
        bindings=cur.bindings,
        contradicted_claims=cur.contradicted_claims,
        bumped_pins=cur.bumped_pins,
        verified_quotes=cur.verified_quotes,
        files=cur.files,
    )
    return ProposeOutput(code=code, state=FactState.PROPOSED, run_id=run_id, pins=verified_pins)


def cmd_propose(workspace: FactsWorkspace, payload: ProposeInput) -> ProposeOutput | ProposeBatchOutput:
    if not payload.run_id.strip():
        raise FactsValidationError("--run <id> (or FACTS_RUN_ID) is required for `propose`.")
    register = load_register(workspace.facts_dir, payload.product)
    outputs = tuple(_propose_single_fact(workspace, register, payload.run_id.strip(), draft) for draft in payload.facts)
    save_register(workspace.facts_dir, register)
    if payload.batch:
        return ProposeBatchOutput(facts=outputs)
    return outputs[0]


def _edit_single_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    run_id: str,
    draft: EditDraftInput,
) -> EditOutput:
    fact = register.facts.get(draft.code)
    if fact is None:
        raise FactsValidationError(f"Fact {draft.code} not found in live register.")
    if fact.state in (FactState.RETIRED, FactState.PROPOSED):
        raise FactsValidationError(f"Cannot `edit` fact {draft.code} in state {fact.state.value}.")

    new_summary = draft.summary.strip() if draft.summary else fact.summary
    if draft.pins:
        verified_pins = _verify_pin_specs(workspace, register, new_summary, draft.pins)
    else:
        specs = tuple(PinSpec(p.repo, p.path, p.symbol, p.quote) for p in fact.pins)
        verified_pins = _verify_pin_specs(workspace, register, new_summary, specs)

    affected = tuple(sorted(c.claim_id for c in register.claims.values() if draft.code in c.codes))
    orig_state = fact.prev_state if fact.state == FactState.UPDATING and fact.prev_state else fact.state
    orig_summary = (
        fact.prev_summary if fact.state == FactState.UPDATING and fact.prev_summary is not None else fact.summary
    )
    orig_pins = fact.prev_pins if fact.state == FactState.UPDATING and fact.prev_pins else fact.pins

    register.facts[draft.code] = Fact(
        code=fact.code,
        state=FactState.UPDATING,
        surface=fact.surface,
        summary=new_summary,
        pins=verified_pins,
        flag=fact.flag,
        kind=fact.kind,
        run_id=run_id,
        prev_state=orig_state,
        prev_summary=orig_summary,
        prev_pins=orig_pins,
        internal_execution=fact.internal_execution,
    )

    cur = _ensure_staged_run(register, run_id)
    contradicted = set(cur.contradicted_claims)
    for cid in affected:
        if register.claims[cid].state == ClaimState.CONTRADICTED:
            contradicted.add(cid)
    staged_edit = StagedFactEdit(
        code=draft.code,
        prev_state=orig_state,
        prev_summary=orig_summary,
        prev_pins=orig_pins,
        summary=new_summary,
        pins=verified_pins,
        affected_claims=affected,
    )
    register.staged_runs[run_id] = StagedFactsChange(
        version=cur.version,
        product=cur.product,
        run_id=run_id,
        base_sha=cur.base_sha,
        source_repository=cur.source_repository,
        source_commit_sha=cur.source_commit_sha,
        branch_outcome=cur.branch_outcome,
        proposed=cur.proposed,
        updating=(*[e for e in cur.updating if e.code != draft.code], staged_edit),
        retired=cur.retired,
        bindings=cur.bindings,
        contradicted_claims=tuple(sorted(contradicted)),
        bumped_pins=cur.bumped_pins,
        verified_quotes=cur.verified_quotes,
        files=cur.files,
    )
    return EditOutput(
        code=draft.code,
        prev_state=orig_state,
        state=FactState.UPDATING,
        run_id=run_id,
        pins=verified_pins,
        affected_claims=affected,
    )


def cmd_edit(workspace: FactsWorkspace, payload: EditInput) -> EditOutput | EditBatchOutput:
    if not payload.run_id.strip():
        raise FactsValidationError("--run <id> (or FACTS_RUN_ID) is required for `edit`.")
    register = load_register(workspace.facts_dir, payload.product)
    outputs = tuple(_edit_single_fact(workspace, register, payload.run_id.strip(), draft) for draft in payload.edits)
    save_register(workspace.facts_dir, register)
    if payload.batch:
        return EditBatchOutput(edits=outputs)
    return outputs[0]


def _verify_symbol_absent_at_head(workspace: FactsWorkspace, fact: Fact) -> None:
    for pin in fact.pins:
        s_dir = _source_dir_for_repo(workspace, pin.repo)
        f_path = s_dir / pin.path if s_dir is not None else None
        if f_path is not None and f_path.is_file():
            sliced = slice_symbol(pin.repo, pin.path, f_path.read_text(encoding="utf-8"), pin.symbol)
            if sliced is not None:
                raise FactsValidationError(
                    f"Pinned symbol {pin.symbol!r} still exists in {pin.path} at HEAD; pass --force or --replaced-by."
                )


def cmd_retire(workspace: FactsWorkspace, payload: RetireInput) -> RetireOutput:
    register = load_register(workspace.facts_dir, payload.product)
    fact = register.facts.get(payload.code)
    if fact is None:
        raise FactsValidationError(f"Fact {payload.code} not found in live register.")

    if not payload.force and payload.replaced_by is None:
        _verify_symbol_absent_at_head(workspace, fact)

    prev_state = fact.state
    _, unbound = retire_fact_code(
        register,
        payload.code,
        reason=payload.reason,
        retired_at="2026-12-02",
        replaced_by=payload.replaced_by,
        run_id=payload.run_id,
    )

    if payload.run_id:
        cur = _ensure_staged_run(register, payload.run_id)
        ret_entry = StagedFactRetirement(
            code=payload.code,
            prev_state=prev_state,
            reason=payload.reason.strip(),
            replaced_by=payload.replaced_by,
            unbound_claims=unbound,
        )
        register.staged_runs[payload.run_id] = StagedFactsChange(
            version=cur.version,
            product=cur.product,
            run_id=payload.run_id,
            base_sha=cur.base_sha,
            source_repository=cur.source_repository,
            source_commit_sha=cur.source_commit_sha,
            branch_outcome=cur.branch_outcome,
            proposed=cur.proposed,
            updating=cur.updating,
            retired=(*[r for r in cur.retired if r.code != payload.code], ret_entry),
            bindings=cur.bindings,
            contradicted_claims=cur.contradicted_claims,
            bumped_pins=cur.bumped_pins,
            verified_quotes=cur.verified_quotes,
            files=cur.files,
        )

    save_register(workspace.facts_dir, register)
    return RetireOutput(
        code=payload.code,
        prev_state=prev_state,
        state=FactState.RETIRED,
        replaced_by=payload.replaced_by,
        unbound_claims=unbound,
    )


def _line_text_from_page(workspace: FactsWorkspace, page: str, line_num: int) -> str:
    page_file = workspace.docs_dir / page
    if not page_file.is_file():
        return ""
    lines = page_file.read_text(encoding="utf-8").splitlines()
    if 1 <= line_num <= len(lines):
        return lines[line_num - 1].strip()
    return ""


def _bind_single_claim(
    workspace: FactsWorkspace,
    register: FactsRegister,
    page: str,
    run_id: str | None,
    draft: BindDraftInput,
) -> BindOutput:
    if (draft.line is None) == (draft.claim_id is None):
        raise FactsValidationError("Specify exactly one of --line or --claim.")
    if not draft.codes and not draft.prose:
        raise FactsValidationError("Specify --codes or --prose when binding a claim.")
    for code in draft.codes:
        if code in register.retired or code not in register.facts:
            raise FactsValidationError(f"Cannot bind to unknown or retired fact code {code}.")

    existing: Claim | None = None
    if draft.claim_id is not None:
        existing = register.claims.get(draft.claim_id)
        if existing is None:
            raise FactsValidationError(f"Unknown claim ID: {draft.claim_id}")
    elif draft.line is not None:
        existing = next(
            (c for c in register.claims.values() if c.page == page and c.line == draft.line),
            None,
        )

    existed_before = existing is not None
    cid = existing.claim_id if existing is not None else mint_claim_id(register)
    line_num = draft.line if draft.line is not None else (existing.line if existing is not None else 1)
    prev_state = existing.state if existing is not None else ClaimState.UNBOUND
    prev_codes = existing.codes if existing is not None else ()
    claim_text = (
        existing.text if existing is not None and existing.text else _line_text_from_page(workspace, page, line_num)
    )

    if draft.prose and not draft.codes:
        next_state = ClaimState.PROSE_BACKED
        pending_run = None
    elif run_id is not None:
        next_state = existing.state if existing is not None else ClaimState.UNBOUND
        pending_run = run_id
    else:
        next_state = ClaimState.FRESH
        pending_run = None

    updated = Claim(
        claim_id=cid,
        page=page,
        line=line_num,
        end_line=existing.end_line if existing is not None else line_num,
        state=next_state,
        text=claim_text,
        codes=draft.codes,
        cross_codes=existing.cross_codes if existing is not None else (),
        prose_ref=draft.prose,
        pending_run_id=pending_run,
        prev_state=prev_state,
        heading_path=existing.heading_path if existing is not None else "",
    )
    register.claims[cid] = updated

    if run_id is not None and draft.codes:
        cur = _ensure_staged_run(register, run_id)
        b_entry = StagedClaimBinding(
            claim_id=cid,
            page=page,
            line=line_num,
            prev_state=prev_state,
            prev_codes=prev_codes,
            codes=draft.codes,
            prose_ref=draft.prose,
            text=claim_text,
            existed_before_run=existed_before,
        )
        register.staged_runs[run_id] = StagedFactsChange(
            version=cur.version,
            product=cur.product,
            run_id=run_id,
            base_sha=cur.base_sha,
            source_repository=cur.source_repository,
            source_commit_sha=cur.source_commit_sha,
            branch_outcome=cur.branch_outcome,
            proposed=cur.proposed,
            updating=cur.updating,
            retired=cur.retired,
            bindings=(*[b for b in cur.bindings if b.claim_id != cid], b_entry),
            contradicted_claims=cur.contradicted_claims,
            bumped_pins=cur.bumped_pins,
            verified_quotes=cur.verified_quotes,
            files=cur.files,
        )

    return BindOutput(
        claim_id=cid,
        page=page,
        line=line_num,
        state=next_state,
        pending_run_id=pending_run,
        codes=draft.codes,
        prose=draft.prose,
    )


def cmd_bind(workspace: FactsWorkspace, payload: BindInput) -> BindOutput | BindBatchOutput:
    register = load_register(workspace.facts_dir, payload.product)
    outputs = tuple(
        _bind_single_claim(workspace, register, payload.page, payload.run_id, draft) for draft in payload.bindings
    )
    save_register(workspace.facts_dir, register)
    if payload.batch:
        return BindBatchOutput(bindings=outputs)
    return outputs[0]


def cmd_export(workspace: FactsWorkspace, payload: ExportInput) -> ExportOutput:
    if not payload.run_id.strip():
        raise FactsValidationError("--run <id> (or FACTS_RUN_ID) is required for `export`.")
    register = load_register(workspace.facts_dir, payload.product)
    run_id = payload.run_id.strip()
    cur = _ensure_staged_run(register, run_id)

    contradicted = set(cur.contradicted_claims)
    for claim in register.claims.values():
        if claim.state == ClaimState.CONTRADICTED:
            contradicted.add(claim.claim_id)

    quotes: list[VerifiedQuoteEntry] = []
    for prop in cur.proposed:
        for pin in prop.pins:
            quotes.append(VerifiedQuoteEntry(code=prop.code, repo=pin.repo, path=pin.path, quote=pin.quote))
    for upd in cur.updating:
        for pin in upd.pins:
            quotes.append(VerifiedQuoteEntry(code=upd.code, repo=pin.repo, path=pin.path, quote=pin.quote))

    final_staged = StagedFactsChange(
        version=cur.version,
        product=register.product,
        run_id=run_id,
        base_sha=cur.base_sha,
        source_repository=cur.source_repository or "PostHog/posthog",
        source_commit_sha=register.repos.get("posthog") or cur.source_commit_sha,
        branch_outcome=cur.branch_outcome,
        proposed=cur.proposed,
        updating=cur.updating,
        retired=cur.retired,
        bindings=cur.bindings,
        contradicted_claims=tuple(sorted(contradicted)),
        bumped_pins=cur.bumped_pins,
        verified_quotes=tuple(quotes),
        files=cur.files,
    )

    facts_root = resolve_facts_root(workspace.facts_dir)
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    resolved_out = payload.out_path if payload.out_path.is_absolute() else (repo_root / payload.out_path)
    dump_staged_change(final_staged, resolved_out)

    return ExportOutput(
        run_id=run_id,
        out=str(payload.out_path),
        proposed=tuple(p.code for p in final_staged.proposed),
        updating=tuple(u.code for u in final_staged.updating),
        retired=tuple(r.code for r in final_staged.retired),
        bindings=tuple(b.claim_id for b in final_staged.bindings),
    )


def _apply_settle_merged(
    register: FactsRegister,
    staged: StagedFactsChange,
) -> tuple[list[SettleFactTransition], list[SettleClaimTransition], str | None]:
    fact_transitions: list[SettleFactTransition] = []
    claim_transitions: list[SettleClaimTransition] = []
    settled_claims: set[str] = set()

    for upd in staged.updating:
        existing = register.facts.get(upd.code)
        register.facts[upd.code] = Fact(
            code=upd.code,
            state=FactState.FRESH,
            surface=existing.surface if existing else "api",
            summary=upd.summary,
            pins=upd.pins,
            flag=existing.flag if existing else None,
            kind=existing.kind if existing else "behavior",
            internal_execution=existing.internal_execution if existing else False,
        )
        fact_transitions.append(SettleFactTransition(upd.code, FactState.UPDATING, FactState.FRESH))
        for cid in upd.affected_claims:
            cl = register.claims.get(cid)
            if cl is not None and cl.state in (ClaimState.CONTRADICTED, ClaimState.STALE) and cid not in settled_claims:
                settled_claims.add(cid)
                prev = cl.state
                register.claims[cid] = Claim(
                    claim_id=cl.claim_id,
                    page=cl.page,
                    line=cl.line,
                    end_line=cl.end_line,
                    state=ClaimState.FRESH,
                    text=cl.text,
                    codes=cl.codes,
                    cross_codes=cl.cross_codes,
                    prose_ref=cl.prose_ref,
                    heading_path=cl.heading_path,
                )
                claim_transitions.append(SettleClaimTransition(cid, prev, ClaimState.FRESH))

    for prop in staged.proposed:
        register.facts[prop.code] = Fact(
            code=prop.code,
            state=FactState.FRESH,
            surface=prop.surface,
            summary=prop.summary,
            pins=prop.pins,
            flag=prop.flag,
        )
        fact_transitions.append(SettleFactTransition(prop.code, FactState.PROPOSED, FactState.FRESH))

    for ret in staged.retired:
        register.facts.pop(ret.code, None)
        if ret.code not in register.retired:
            register.retired[ret.code] = RetiredTombstone(
                code=ret.code,
                surface="api",
                kind="behavior",
                summary="",
                reason=ret.reason,
                retired_at="2026-12-02",
                replaced_by=ret.replaced_by,
            )
        fact_transitions.append(SettleFactTransition(ret.code, ret.prev_state, FactState.RETIRED))

    for bind in staged.bindings:
        existing_cl = register.claims.get(bind.claim_id)
        from_state = existing_cl.state if existing_cl is not None else bind.prev_state
        register.claims[bind.claim_id] = Claim(
            claim_id=bind.claim_id,
            page=bind.page,
            line=bind.line,
            end_line=existing_cl.end_line if existing_cl is not None else bind.line,
            state=ClaimState.FRESH,
            text=existing_cl.text if existing_cl is not None and existing_cl.text else bind.text,
            codes=bind.codes,
            cross_codes=existing_cl.cross_codes if existing_cl is not None else (),
            prose_ref=bind.prose_ref,
            heading_path=existing_cl.heading_path if existing_cl is not None else "",
        )
        if bind.claim_id not in settled_claims:
            settled_claims.add(bind.claim_id)
            claim_transitions.append(SettleClaimTransition(bind.claim_id, from_state, ClaimState.FRESH))

    for cid in staged.contradicted_claims:
        cl = register.claims.get(cid)
        if cl is not None and cl.state == ClaimState.CONTRADICTED and cid not in settled_claims:
            settled_claims.add(cid)
            register.claims[cid] = Claim(
                claim_id=cl.claim_id,
                page=cl.page,
                line=cl.line,
                end_line=cl.end_line,
                state=ClaimState.FRESH,
                text=cl.text,
                codes=cl.codes,
                cross_codes=cl.cross_codes,
                prose_ref=cl.prose_ref,
                heading_path=cl.heading_path,
            )
            claim_transitions.append(SettleClaimTransition(cid, ClaimState.CONTRADICTED, ClaimState.FRESH))

    # Bump codeReferencedHash strictly last on merge.
    ref_hash = staged.source_commit_sha or register.repos.get("posthog")
    register.code_referenced_hash = ref_hash
    return fact_transitions, claim_transitions, ref_hash


def _apply_settle_closed(
    register: FactsRegister,
    staged: StagedFactsChange,
    pr_number: int,
) -> tuple[list[SettleFactTransition], list[SettleClaimTransition]]:
    fact_transitions: list[SettleFactTransition] = []
    claim_transitions: list[SettleClaimTransition] = []
    burned_codes = {prop.code for prop in staged.proposed}

    for upd in staged.updating:
        existing = register.facts.get(upd.code)
        register.facts[upd.code] = Fact(
            code=upd.code,
            state=FactState.STALE,
            surface=existing.surface if existing else "api",
            summary=upd.prev_summary,
            pins=upd.prev_pins,
            flag=existing.flag if existing else None,
            kind=existing.kind if existing else "behavior",
            internal_execution=existing.internal_execution if existing else False,
        )
        fact_transitions.append(SettleFactTransition(upd.code, FactState.UPDATING, FactState.STALE))

    for prop in staged.proposed:
        register.facts.pop(prop.code, None)
        register.retired[prop.code] = RetiredTombstone(
            code=prop.code,
            surface=prop.surface,
            kind="behavior",
            summary=prop.summary,
            reason=f"Burned when PR #{pr_number} closed without merging.",
            retired_at="2026-12-02",
        )
        fact_transitions.append(SettleFactTransition(prop.code, FactState.PROPOSED, FactState.RETIRED))

    for ret in staged.retired:
        register.facts.pop(ret.code, None)
        existing_tomb = register.retired.get(ret.code)
        kept_replacement = (
            None
            if ret.replaced_by in burned_codes
            else (existing_tomb.replaced_by if existing_tomb else ret.replaced_by)
        )
        register.retired[ret.code] = RetiredTombstone(
            code=ret.code,
            surface=existing_tomb.surface if existing_tomb else "api",
            kind=existing_tomb.kind if existing_tomb else "behavior",
            summary=existing_tomb.summary if existing_tomb else "",
            reason=ret.reason,
            retired_at=existing_tomb.retired_at if existing_tomb and existing_tomb.retired_at else "2026-12-02",
            replaced_by=kept_replacement,
        )
        fact_transitions.append(SettleFactTransition(ret.code, ret.prev_state, FactState.RETIRED))

    for bind in staged.bindings:
        if not bind.existed_before_run:
            register.claims.pop(bind.claim_id, None)
        elif bind.claim_id in register.claims:
            cl = register.claims[bind.claim_id]
            register.claims[bind.claim_id] = Claim(
                claim_id=cl.claim_id,
                page=cl.page,
                line=cl.line,
                end_line=cl.end_line,
                state=bind.prev_state,
                text=cl.text,
                codes=bind.prev_codes,
                cross_codes=cl.cross_codes,
                prose_ref=cl.prose_ref,
                heading_path=cl.heading_path,
            )

    for cid in staged.contradicted_claims:
        cl = register.claims.get(cid)
        if cl is not None and cl.state == ClaimState.CONTRADICTED:
            register.claims[cid] = Claim(
                claim_id=cl.claim_id,
                page=cl.page,
                line=cl.line,
                end_line=cl.end_line,
                state=ClaimState.STALE,
                text=cl.text,
                codes=cl.codes,
                cross_codes=cl.cross_codes,
                prose_ref=cl.prose_ref,
                heading_path=cl.heading_path,
            )
            claim_transitions.append(SettleClaimTransition(cid, ClaimState.CONTRADICTED, ClaimState.STALE))

    return fact_transitions, claim_transitions


def cmd_settle(workspace: FactsWorkspace, payload: SettleInput) -> SettleOutput:
    facts_root = resolve_facts_root(workspace.facts_dir)
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    staged_path = (
        payload.staged_path
        if payload.staged_path.is_absolute() or payload.staged_path.is_file()
        else (repo_root / payload.staged_path)
    )
    staged = load_staged_change(staged_path)
    if staged.run_id != payload.run_id:
        raise FactsValidationError(
            f"Run ID mismatch: settle asked for {payload.run_id!r}, staged file holds {staged.run_id!r}."
        )
    if staged.product and staged.product != payload.product:
        raise FactsValidationError(
            f"Product mismatch: settle asked for {payload.product!r}, staged file holds {staged.product!r}."
        )

    register = load_register(workspace.facts_dir, payload.product)
    if payload.outcome == SettleOutcome.MERGED:
        f_trans, c_trans, ref_hash = _apply_settle_merged(register, staged)
    else:
        f_trans, c_trans = _apply_settle_closed(register, staged, payload.pr_number)
        ref_hash = None

    register.staged_runs.pop(payload.run_id, None)
    save_register(workspace.facts_dir, register)
    return SettleOutput(
        run_id=payload.run_id,
        pr=payload.pr_number,
        outcome=payload.outcome,
        facts=tuple(f_trans),
        claims=tuple(c_trans),
        code_referenced_hash=ref_hash,
    )
