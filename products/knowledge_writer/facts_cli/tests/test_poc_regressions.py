"""PoC regression tests for `facts_cli.models` and `facts_cli.tools`."""

from __future__ import annotations

from pathlib import Path

import pytest

from products.knowledge_writer.facts_cli.models import (
    detect_code_comment_conflict,
    load_register,
    mint_fact_code,
    retire_fact_code,
    save_register,
    validate_register_completeness,
)
from products.knowledge_writer.facts_cli.tools import (
    FactsSearchIndex,
    classify_pin,
    compute_impact,
    extract_query_tokens,
    inspect_feature_flag_gate,
    is_excluded_source_path,
    is_internal_execution_path,
    reconcile_human_mdx,
    slice_symbol,
    split_mdx,
)
from products.knowledge_writer.facts_cli.types import Claim, ClaimState, FactState, PinDeltaKind

from .conftest import write_sample_aio_workspace


def test_mdx_steps_wrapper_does_not_invert_fenced_code_blocks() -> None:
    mdx = (
        "---\n"
        "title: Install AI observability\n"
        "---\n\n"
        "<Steps>\n"
        '<Step title="Install the Python SDK">\n\n'
        "Install `posthog` with pip before initializing the OpenAI wrapper.\n\n"
        "```bash\n"
        "pip install posthog openai\n"
        "```\n\n"
        "Configure the client with your project API key:\n\n"
        "```python\n"
        "from posthog.ai.openai import OpenAI\n"
        "client = OpenAI(posthog_client=posthog)\n"
        "```\n\n"
        "</Step>\n"
        "</Steps>\n"
    )
    pieces = split_mdx("contents/docs/ai-engineering/install.mdx", mdx)
    kinds = [p.kind for p in pieces]
    assert kinds.count("code") == 2
    assert kinds.count("paragraph") == 2

    wrapper_pieces = [p for p in pieces if p.kind == "jsx"]
    assert len(wrapper_pieces) == 4
    assert all(p.pre_state == ClaimState.STRUCTURAL and not p.mappable for p in wrapper_pieces)

    code_pieces = [p for p in pieces if p.kind == "code"]
    assert "pip install posthog openai" in code_pieces[0].text
    assert "from posthog.ai.openai import OpenAI" in code_pieces[1].text


def test_cross_facts_adjacent_seam_impact_resolves_surveys_and_tracing(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    register = load_register(ws.facts_dir, "ai-observability")

    impact = compute_impact(register, ["AIO-API-F-0042", "AIO-PY-F-0009"])
    assert [p.page for p in impact.pages] == ["contents/docs/ai-engineering/observability.mdx"]
    seam_codes = {(s.product, s.code) for s in impact.seams}
    assert ("tracing", "TRC-API-F-0019") in seam_codes
    assert ("surveys", "SRV-UI-F-0004") in seam_codes


def test_feature_flag_gate_defers_unreleased_flag_without_deferring_unflag_or_context() -> None:
    unreleased_diff = (
        "+++ b/frontend/src/lib/constants.tsx\n"
        "+    AI_OBSERVABILITY_HOME: 'ai-observability-home',\n"
        "+++ b/products/ai_observability/frontend/Home.tsx\n"
        "+    if (!featureFlags[FEATURE_FLAGS.AI_OBSERVABILITY_HOME]) return null;\n"
    )
    added = inspect_feature_flag_gate("feat(aio): home page behind the nav flag (#140429)", unreleased_diff)
    assert added.is_deferred_unreleased is True
    assert "AI_OBSERVABILITY_HOME" in added.added_flags
    assert added.removed_flags == ()

    unflag_diff = (
        "--- a/products/ai_observability/frontend/Home.tsx\n"
        "-    if (!featureFlags[FEATURE_FLAGS.AI_OBSERVABILITY_HOME]) return null;\n"
        "+    return <AIObservabilityHome />;\n"
    )
    removed = inspect_feature_flag_gate("feat(aio): ship home page to everyone", unflag_diff)
    assert removed.is_deferred_unreleased is False
    assert "AI_OBSERVABILITY_HOME" in removed.removed_flags

    context_only_diff = (
        " const enabled = featureFlags[FEATURE_FLAGS.AI_OBSERVABILITY_HOME];\n"
        "-const MAX_SPANS = 100;\n"
        "+const MAX_SPANS = 500;\n"
    )
    context_only = inspect_feature_flag_gate("fix(aio): raise span display cap to 500", context_only_diff)
    assert context_only.is_deferred_unreleased is False


def test_excluded_globs_vs_behavior_affecting_backend_internals() -> None:
    for excluded_path in (
        "products/ai_observability/backend/tests/test_traces.py",
        "products/ai_observability/frontend/__tests__/TraceView.test.tsx",
        "products/ai_observability/backend/migrations/0004_add_index.py",
        "products/ai_observability/backend/admin/trace_admin.py",
        "products/ai_observability/backend/management/commands/backfill_traces.py",
        "products/ai_observability/backend/models/raw_traces_sql.py",
        "products/ai_observability/backend/facade/service_jwt.py",
    ):
        assert is_excluded_source_path("posthog", excluded_path) is True, excluded_path

    for internal_behavior_path in (
        "products/ai_observability/backend/services/cost_calculator.py",
        "nodejs/src/cdp/consumers/cdp-source-webhooks.consumer.ts",
        "posthog/temporal/ai_observability/evaluation_event_io.py",
        "products/ai_observability/backend/facade/today_highlights.py",
    ):
        assert is_excluded_source_path("posthog", internal_behavior_path) is False, internal_behavior_path
        assert is_internal_execution_path("posthog", internal_behavior_path) is True, internal_behavior_path

    for public_entrypoint_path in (
        "products/ai_observability/backend/presentation/views/trace_distributed_traces.py",
        "products/ai_observability/frontend/ConversationDisplay/TraceView/NodeDetailHeader.tsx",
        "products/ai_observability/mcp/tools.yaml",
    ):
        assert is_excluded_source_path("posthog", public_entrypoint_path) is False, public_entrypoint_path
        assert is_internal_execution_path("posthog", public_entrypoint_path) is False, public_entrypoint_path


def test_executable_control_flow_overrides_stale_comments_conflict_detection() -> None:
    slice_text = (
        "export const template = {\n"
        "  code: `\n"
        "    let response := fetch(url, options)\n"
        "    if (response.status >= 400) {\n"
        "      throw Error('Failed to create task')\n"
        "    }\n"
        "  `,\n"
        "  inputs_schema: [\n"
        "    {\n"
        "      key: 'max_concurrent_tasks',\n"
        "      description: 'New runs are skipped gracefully while tasks are still running.',\n"
        "    },\n"
        "  ],\n"
        "}\n"
    )
    conflict = detect_code_comment_conflict(
        "When max_concurrent_tasks is reached (HTTP 409), new runs are skipped gracefully instead of failing.",
        "description: 'New runs are skipped gracefully while tasks are still running.',",
        slice_text,
    )
    assert conflict is not None
    assert "code-comment-conflict" in conflict

    clean = detect_code_comment_conflict(
        "Throws an Error whenever response.status >= 400 (including HTTP 409).",
        "if (response.status >= 400) {",
        slice_text,
    )
    assert clean is None


def test_two_pass_human_mdx_reanchoring_keeps_exact_matches_and_marks_edited_paragraph_unverified_human() -> None:
    page = "contents/docs/ai-engineering/observability.mdx"
    para_a = "PostHog captures `$ai_generation` events automatically when you wrap the OpenAI SDK."
    para_b_old = "AI events support `$ai_input` payloads up to 5 MB by default on ingestion."
    para_b_edited = "AI events support `$ai_input` payloads up to 8 MB by default on the capture endpoint."
    para_c = "Group related generations together with `$ai_trace_id` and `$ai_session_id`."

    prev_claims = (
        Claim(
            claim_id="CLM-ai-obs-001",
            page=page,
            line=5,
            end_line=5,
            state=ClaimState.FRESH,
            text=para_a,
            codes=("AIO-PY-F-0001",),
        ),
        Claim(
            claim_id="CLM-ai-obs-002",
            page=page,
            line=7,
            end_line=7,
            state=ClaimState.FRESH,
            text=para_b_old,
            codes=("AIO-API-F-0042",),
        ),
        Claim(
            claim_id="CLM-ai-obs-003",
            page=page,
            line=9,
            end_line=9,
            state=ClaimState.FRESH,
            text=para_c,
            codes=("AIO-API-F-0061",),
        ),
    )

    edited_mdx = f"---\ntitle: Observability\n---\n\n{para_a}\n\n## Payload sizing\n\n{para_b_edited}\n\n{para_c}\n"
    next_pieces = split_mdx(page, edited_mdx)
    rec = reconcile_human_mdx(prev_claims, next_pieces, docs_commit="docs9999")

    assert rec.exact_same_page == 2
    assert rec.human_edited == 1
    assert rec.retired_claim_ids == ()

    by_id = {c.claim_id: c for c in rec.reconciled_claims}
    assert by_id["CLM-ai-obs-001"].state == ClaimState.FRESH
    assert by_id["CLM-ai-obs-003"].state == ClaimState.FRESH
    assert by_id["CLM-ai-obs-003"].line == 11

    assert by_id["CLM-ai-obs-002"].state == ClaimState.UNVERIFIED_HUMAN
    assert by_id["CLM-ai-obs-002"].codes == ("AIO-API-F-0042",)
    assert "8 MB" in by_id["CLM-ai-obs-002"].text


def test_register_monotonicity_pin_classification_fts5_search_and_zero_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    register = load_register(ws.facts_dir, "ai-observability")

    # Retired `AIO-API-F-0108` forces next API code to be `AIO-API-F-0109`.
    minted = mint_fact_code(register, "api")
    assert minted == "AIO-API-F-0109"

    # Completeness passes on clean sample register.
    comp_ok = validate_register_completeness(register, docs_dir=ws.docs_dir)
    assert comp_ok.ok is True
    assert comp_ok.errors == ()

    # Retiring `AIO-PY-F-0009` tombstones it and unbinds `CLM-ai-obs-022`.
    tombstone, unbound = retire_fact_code(
        register,
        "AIO-PY-F-0009",
        reason="Removed legacy taggers",
        retired_at="2026-12-02",
    )
    assert tombstone.code == "AIO-PY-F-0009"
    assert unbound == ("CLM-ai-obs-022",)
    save_register(ws.facts_dir, register)

    reloaded = load_register(ws.facts_dir, "ai-observability")
    assert "AIO-PY-F-0009" in reloaded.retired
    assert "AIO-PY-F-0009" not in reloaded.facts

    # Pin classification: same MD5, recheck (MD5 changed, quote preserved), stale (quote gone), relocated.
    pin = reloaded.facts["AIO-API-F-0018"].pins[0]
    same_cls = classify_pin(
        pin,
        head_commit="c2",
        file_text="# top-level comment\n" + (ws.source_dir / "rust/capture/src/ai.rs").read_text(encoding="utf-8"),
    )
    assert same_cls.kind == PinDeltaKind.SAME

    recheck_cls = classify_pin(
        pin,
        head_commit="c3",
        file_text=(
            "pub fn validate_ai_event(payload: &[u8]) -> bool {\n"
            '    let event_name = "$ai_generation";\n'
            "    payload.len() >= 2 && !event_name.is_empty()\n"
            "}\n"
        ),
    )
    assert recheck_cls.kind == PinDeltaKind.RECHECK

    relocated_cls = classify_pin(
        pin,
        head_commit="c4",
        file_text=None,
        repo_files={
            "rust/capture/src/ai_v2.rs": (ws.source_dir / "rust/capture/src/ai.rs").read_text(encoding="utf-8")
        },
    )
    assert relocated_cls.kind == PinDeltaKind.RELOCATED
    assert relocated_cls.updated_pin is not None
    assert relocated_cls.updated_pin.path == "rust/capture/src/ai_v2.rs"

    sliced = slice_symbol(
        "posthog",
        "posthog/hogql_queries/ai/trace_query_runner.py",
        (ws.source_dir / "posthog/hogql_queries/ai/trace_query_runner.py").read_text(encoding="utf-8"),
        "TraceQueryRunner",
    )
    assert sliced is not None
    assert "ai_session_id" in sliced.text

    exact_ids, general_terms = extract_query_tokens(
        "See [docs](/docs/ai-observability/overview) and send `12,000,000` bytes or click **Load more** on `/i/v1/traces`."
    )
    assert "12000000" in exact_ids
    assert "Load more" in exact_ids
    assert "/i/v1/traces" in exact_ids
    assert not any("/docs/" in tok for tok in exact_ids)
    assert "12000000" in general_terms

    idx = FactsSearchIndex.from_register(reloaded)
    try:
        hits = idx.search("`$ai_session_id` TraceQueryRunner", surfaces=("api",), states=(FactState.FRESH,), limit=5)
        assert hits[0].code == "AIO-API-F-0061"
    finally:
        idx.close()

    captured = capsys.readouterr()
    assert captured.err == ""
