"""Tests for Temporal injection, server `facts_guard`, flag gating, and two-repo publishing."""

from __future__ import annotations

import os
import json
import base64
import tempfile
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from unittest.mock import MagicMock, patch

from django.conf import settings

import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models.integration import GitHubIntegration

from products.knowledge_writer.backend.facade.contracts import DocsRequest
from products.knowledge_writer.backend.facade.enums import DocsChangeKind, DocsRequestSource
from products.knowledge_writer.backend.logic.facts_guard import (
    FACTS_CHANGE_ARTIFACT_NAME,
    FactsChangeRefused,
    guard_facts_change,
    parse_facts_change,
)
from products.knowledge_writer.backend.logic.facts_runner import (
    COMPANION_PR_START,
    FACTS_CLI_ATTACHMENT_NAME,
    FACTS_PULL_REQUEST_STATE_KEY,
    FACTS_SANDBOX_SCRIPT_PATH,
    PUBLISH_STAGE_STATE_KEY,
    DerivedLaunchConfig,
    build_derived_launch_artifacts,
    publish_two_repo_change,
    run_independent_facts_judge,
    settle_derived_pull_request_in_python,
    verify_dockerfile_facts_install,
)
from products.knowledge_writer.backend.logic.grounding import GroundingResult
from products.knowledge_writer.backend.logic.product_scope import (
    DERIVED_KNOWLEDGE_FLAG,
    is_derived_knowledge_enabled,
    match_registered_product,
    parse_registered_product,
)
from products.knowledge_writer.backend.logic.records import (
    BASE_SHA_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    SourceChange,
    WriterPullRequest,
    request_json,
    source_change_json,
)
from products.knowledge_writer.backend.logic.server_commit import REGULAR_FILE_MODE, BaseEntry, BaseTree, build_commit
from products.knowledge_writer.backend.logic.writer_change import WRITER_CHANGE_ARTIFACT_NAME, WriterChange
from products.knowledge_writer.backend.settings import WriterSettings
from products.knowledge_writer.backend.temporal.publish_workflow import (
    PublishInputs,
    PublishWorkflow,
    publish_docs_pull_request_activity,
    settle_publication_activity,
    start_held_requests_activity,
)
from products.knowledge_writer.backend.temporal.pull_request_workflow import PullRequestInputs
from products.knowledge_writer.facts_cli.tests.conftest import write_sample_aio_workspace
from products.knowledge_writer.facts_cli.types import (
    CallerRole,
    CheckAction,
    CheckInput,
    FactsWorkspace,
    SettleOutcome,
    VerdictKind,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

REPO_ROOT = Path(settings.BASE_DIR)
SANDBOX_DOCKERFILE = REPO_ROOT / "products/tasks/backend/sandbox/images/Dockerfile.sandbox-base"

BASE_CODES_YAML = yaml.safe_dump(
    {
        "prefix": "AIO",
        "codes": ["AIO-CH-01"],
        "leafCodes": ["AIO-API-F-0018", "AIO-API-F-0042"],
        "retired": {},
        "retiredLeaves": {
            "AIO-API-F-0009": {
                "surface": "api",
                "kind": "endpoint",
                "summary": "Legacy tagger endpoint.",
                "reason": "Removed in #140435.",
                "retiredAt": "2026-11-01",
            }
        },
    },
    sort_keys=False,
)
BASE_TOOL_YAML = yaml.safe_dump(
    {"slug": "ai-observability", "prefix": "AIO", "use_cases": [], "chapters": []},
    sort_keys=False,
)
BASE_DOCSMAP_JSON = (
    json.dumps(
        {
            "product": "ai-observability",
            "pages": {
                "contents/docs/ai-engineering/observability.mdx": {
                    "pieces": [
                        {
                            "claimId": "CLM-ai-obs-003",
                            "line": 9,
                            "endLine": 9,
                            "state": "fresh",
                            "text": "AI events support payloads up to 5 MB by default.",
                            "facts": ["AIO-API-F-0042"],
                            "crossFacts": ["TRC-API-F-0019"],
                        }
                    ]
                }
            },
        },
        indent=2,
    )
    + "\n"
)
BASE_REACH_JSON = json.dumps({"product": "ai-observability", "symbols": {}}, indent=2) + "\n"
BASE_API_JSONL = (
    json.dumps(
        {
            "code": "AIO-API-F-0018",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Validates $ai_generation events.",
            "flag": None,
            "pins": [],
        }
    )
    + "\n"
    + json.dumps(
        {
            "code": "AIO-API-F-0042",
            "state": "fresh",
            "surface": "api",
            "kind": "limit",
            "summary": "Caps default AI capture payload size at 5 MB.",
            "flag": None,
            "pins": [],
        }
    )
    + "\n"
)


def _git_unified_patch(base_text: str, head_text: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        b_path = Path(tmp, "base")
        h_path = Path(tmp, "head")
        b_path.write_text(base_text, encoding="utf-8")
        h_path.write_text(head_text, encoding="utf-8")
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--unified=3", str(b_path), str(h_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        lines = proc.stdout.splitlines(keepends=True)
        hunk_idx = next((idx for idx, line in enumerate(lines) if line.startswith("@@ ")), len(lines))
        return "".join(lines[hunk_idx:])


def _base_facts_tree() -> BaseTree:
    texts = {
        "facts/ai-observability/codes.yml": BASE_CODES_YAML,
        "facts/ai-observability/tool.yml": BASE_TOOL_YAML,
        "facts/ai-observability/docsmap.json": BASE_DOCSMAP_JSON,
        "facts/ai-observability/reach.json": BASE_REACH_JSON,
        "facts/ai-observability/facts/api.jsonl": BASE_API_JSONL,
    }
    entries: dict[str, BaseEntry | None] = {
        path: BaseEntry(mode=REGULAR_FILE_MODE, oid=f"oid-{idx}") for idx, path in enumerate(texts)
    }
    for directory in ("facts", "facts/ai-observability", "facts/ai-observability/facts"):
        entries[directory] = BaseEntry(mode=0o040000, oid=f"dir-{directory}")
    return BaseTree(entries=entries, texts=texts)


def _make_manifest_bytes(
    *,
    branch_outcome: str = "facts_and_docs",
    files: list[dict],
    product: str = "ai-observability",
) -> bytes:
    return json.dumps(
        {
            "version": 1,
            "product": product,
            "base_sha": "f" * 40,
            "source_repository": "PostHog/posthog",
            "source_commit_sha": "3" * 40,
            "branch_outcome": branch_outcome,
            "summary": {
                "bumped_pins": 0,
                "updated_facts": ["AIO-API-F-0042"],
                "retired_facts": [],
                "minted_facts": [],
            },
            "verified_quotes": [
                {
                    "code": "AIO-API-F-0042",
                    "repo": "PostHog/posthog",
                    "path": "rust/capture/src/ai_limits.rs",
                    "quote": "pub const AI_MAX_BYTES: usize = 12_000_000;",
                }
            ],
            "files": files,
        }
    ).encode("utf-8")


# --- 1. Flag-off fail-closed matrix & product scope matching ---


@pytest.mark.parametrize(
    "flag_state, facts_repo, expected_enabled",
    [
        (False, "PostHog/context-mill", False),
        (True, "", False),
        (None, "PostHog/context-mill", False),
        (True, "PostHog/context-mill", True),
    ],
)
def test_flag_off_fail_closed_matrix(
    flag_state: bool | None,
    facts_repo: str,
    expected_enabled: bool,
) -> None:
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")
    with (
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=flag_state) as mock_flag,
        patch.dict(os.environ, {"KNOWLEDGE_WRITER_FACTS_REPOSITORY": facts_repo}, clear=False),
    ):
        result = is_derived_knowledge_enabled(fake_team, facts_repository=facts_repo)
        assert result is expected_enabled
        if facts_repo:
            mock_flag.assert_called_once_with(DERIVED_KNOWLEDGE_FLAG, fake_team)


def test_product_scope_matches_aio_and_legacy_llm_analytics_paths() -> None:
    raw_yaml = yaml.safe_dump(
        {
            "product": "ai-observability",
            "prefix": "AIO",
            "docs_roots": ["contents/docs/ai-observability", "contents/docs/ai-evals"],
            "repo_prefixes": {
                "PostHog/posthog": [
                    "products/ai_observability/",
                    "products/llm_analytics/",
                    "rust/capture/src/ai_event_",
                ],
                "PostHog/posthog-js": ["packages/ai/"],
            },
            "required_seams": ["surveys", "tracing"],
        }
    )
    prod = parse_registered_product("ai-observability", raw_yaml)
    assert prod.prefix == "AIO"
    assert match_registered_product("PostHog/posthog", ["rust/capture/src/ai_event_limits.rs"], [prod]) == prod
    assert match_registered_product("PostHog/posthog", ["products/llm_analytics/backend/api.py"], [prod]) == prod
    assert match_registered_product("PostHog/posthog-js", ["packages/ai/src/index.ts"], [prod]) == prod
    assert match_registered_product("PostHog/posthog", ["products/feature_flags/backend/api.py"], [prod]) is None


# --- 2. `launch.py` zipapp injection, `FACTS_ROLE=writer`, `FACTS_RUN_ID`, and `Dockerfile.sandbox-base` ---


def test_launch_attaches_standalone_facts_zipapp_and_per_run_internal_sandbox_env() -> None:
    cfg = DerivedLaunchConfig(
        product_slug="ai-observability",
        facts_repository="PostHog/context-mill",
        facts_base_sha="f" * 40,
        docs_repository="PostHog/posthog.com",
        docs_base_sha="b" * 40,
        source_repository="PostHog/posthog",
        source_commit_sha="3" * 40,
        dedupe_id="knowledge_writer:repo_merge:PostHog.posthog#144820",
        run_id="019384a1-0000-7000-8000-000000000001",
    )
    artifacts = build_derived_launch_artifacts(cfg)
    assert artifacts.bundle_bytes.startswith(b"#!/usr/bin/env -S /usr/bin/python3 -I -S\n")
    assert artifacts.internal_sandbox_env["FACTS_ROLE"] == "writer"
    assert artifacts.internal_sandbox_env["FACTS_RUN_ID"] == cfg.run_id
    assert artifacts.internal_sandbox_env["FACTS_PRODUCT"] == "ai-observability"
    assert artifacts.internal_sandbox_env["DOCS_REPO_DIR"] == "/tmp/workspace/repos/posthog/posthog.com"
    assert artifacts.internal_sandbox_env["FACTS_REPO_DIR"] == "/tmp/workspace/repos/posthog/context-mill"
    assert artifacts.internal_sandbox_env["SOURCE_REPO_DIR"] == "/tmp/workspace/repos/posthog/posthog"

    assert len(artifacts.clone_specs) == 3
    assert artifacts.clone_specs[0].repository == "PostHog/posthog.com"
    assert artifacts.clone_specs[0].commit_sha == "b" * 40
    assert artifacts.clone_specs[1].repository == "PostHog/context-mill"
    assert artifacts.clone_specs[1].commit_sha == "f" * 40
    assert artifacts.clone_specs[2].repository == "PostHog/posthog"
    assert artifacts.clone_specs[2].commit_sha == "3" * 40
    assert artifacts.clone_specs[2].shallow is True
    assert artifacts.clone_specs[2].blobless is True

    assert artifacts.extra_run_state["overlap_clone_boot_enabled"] is False
    assert artifacts.extra_run_state["fail_on_any_clone_failure"] is True
    assert artifacts.state_entries["knowledge_writer_product_slug"] == "ai-observability"
    assert str(artifacts.state_entries["knowledge_writer_facts_head_branch"]).startswith(
        "knowledge-writer/facts-ai-observability-"
    )
    assert FACTS_CLI_ATTACHMENT_NAME in artifacts.prompt_section


def test_dockerfile_sandbox_base_builds_and_installs_opt_posthog_scripts_facts() -> None:
    installed_path = verify_dockerfile_facts_install(SANDBOX_DOCKERFILE)
    assert str(installed_path) == FACTS_SANDBOX_SCRIPT_PATH
    dockerfile_text = SANDBOX_DOCKERFILE.read_text(encoding="utf-8")
    assert "build_facts_cli.py" in dockerfile_text
    assert "/opt/posthog/scripts/facts" in dockerfile_text


# --- 3. `MergeCheckWorkflow` independent Judge (`check`, `judge`, `groom`) ---


def test_independent_judge_runs_check_judge_and_groom_under_judge_role(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    # Trigger a `recheck` on AIO-API-F-0018 (quote stays intact, body MD5 changes).
    (ws.source_dir / "rust/capture/src/ai.rs").write_text(
        "pub fn validate_ai_event(payload: &[u8]) -> bool {\n"
        '    let event_name = "$ai_generation";\n'
        "    let non_empty = !payload.is_empty();\n"
        "    non_empty && !event_name.is_empty()\n"
        "}\n",
        encoding="utf-8",
    )
    diff_path = tmp_path / "recheck.patch"
    diff_path.write_text(
        "diff --git a/rust/capture/src/ai.rs b/rust/capture/src/ai.rs\n+    let non_empty = !payload.is_empty();\n",
        encoding="utf-8",
    )

    facts_ws = FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"posthog": ws.source_dir, "posthog.com": ws.docs_dir},
        role=CallerRole.JUDGE,
    )
    decision_clear = run_independent_facts_judge(
        workspace=facts_ws,
        check_input=CheckInput(product="ai-observability", repo="posthog", commit="4317d9ad", diff_path=diff_path),
        claim_evaluator=lambda _claim_id, _text: (VerdictKind.CLEAR, "Helper variable extraction only."),
    )
    assert decision_clear.action == CheckAction.TRIAGE
    assert decision_clear.needs_writer is False
    assert decision_clear.needs_facts_publish is True
    assert decision_clear.judge_outputs[0].refreshed_facts == ("AIO-API-F-0018",)

    # Now simulate a human edit on `posthog.com` -> `groom` evaluates `unverified_human`.
    obs_path = ws.docs_dir / "contents/docs/ai-engineering/observability.mdx"
    obs_path.write_text(
        obs_path.read_text(encoding="utf-8").replace(
            "Groups AI generations under `$ai_trace_id` and optional `$ai_session_id`.",
            "Groups AI generations together via `$ai_trace_id` and `$ai_session_id`.",
        ),
        encoding="utf-8",
    )
    decision_groom = run_independent_facts_judge(
        workspace=facts_ws,
        check_input=CheckInput(product="ai-observability", repo="posthog.com", commit="7bc901e2"),
        groom_evaluator=lambda _claim_id, _text: (VerdictKind.CONTRADICTED, "Dropped optional qualifier."),
    )
    assert decision_groom.needs_writer is True
    assert decision_groom.groom_outputs[0].state.value == "contradicted"


# --- 4. `WriterPullRequestWorkflow` running `settle --merged|--closed` directly in Python ---


def test_writer_pull_request_settlement_runs_directly_in_python_without_sandbox(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    staged_path = tmp_path / "facts-change.json"
    staged_payload = {
        "version": 1,
        "product": "ai-observability",
        "run_id": "run-settle-py",
        "source_repository": "PostHog/posthog",
        "source_commit_sha": "332cb4ac",
        "branch_outcome": "facts_and_docs",
        "staged": {
            "proposed": [
                {
                    "code": "AIO-API-F-0109",
                    "surface": "api",
                    "summary": "Resolves OTel trace link.",
                    "flag": None,
                    "pins": [
                        {
                            "repo": "posthog",
                            "path": "rust/capture/src/ai.rs",
                            "symbol": "validate_ai_event",
                            "commit": "332cb4ac",
                            "md5": "12345678",
                            "quote": 'let event_name = "$ai_generation";',
                        }
                    ],
                }
            ],
            "updating": [],
            "retired": [],
            "bindings": [],
            "contradicted_claims": [],
        },
        "files": [],
    }
    staged_path.write_text(json.dumps(staged_payload), encoding="utf-8")

    server_ws = FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"posthog": ws.source_dir},
        role=CallerRole.SERVER,
    )
    closed_out = settle_derived_pull_request_in_python(
        workspace=server_ws,
        product="ai-observability",
        run_id="run-settle-py",
        pr_number=23110,
        merged=False,
        staged_path=staged_path,
    )
    assert closed_out.outcome == SettleOutcome.CLOSED
    assert closed_out.code_referenced_hash is None
    assert closed_out.facts[0].code == "AIO-API-F-0109"
    assert closed_out.facts[0].to_state.value == "retired"


# --- 5. `facts_guard` security attack matrix ---


@pytest.mark.parametrize(
    "attack_name, mutator, has_writer_change, expected_refusal",
    [
        (
            "path_traversal_outside_facts",
            lambda files: files.append(
                {
                    "path": "scripts/facts-cli/cli.mjs",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"x").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "dotdot_escape",
            lambda files: files.append(
                {
                    "path": "facts/ai-observability/../../package.json",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"{}").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "cross_seam_write",
            lambda files: files.append(
                {
                    "path": "facts/seams/surveys/facts.json",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"[]").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "other_product_write",
            lambda files: files.append(
                {
                    "path": "facts/workflows/codes.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"{}").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "protected_codes_yml_deleted",
            lambda files: files.append({"path": "facts/ai-observability/codes.yml", "status": "deleted"}),
            True,
            "protected_facts_root_deleted",
        ),
        (
            "patch_mismatch",
            lambda files: files.append(
                {
                    "path": "facts/ai-observability/tool.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode((BASE_TOOL_YAML + "# changed\n").encode()).decode(),
                    "patch": "@@ -1,1 +1,1 @@\n-wrong\n+patch\n",
                }
            ),
            True,
            "facts_patch_mismatch",
        ),
        (
            "duplicate_yaml_key",
            lambda files: files.append(
                {
                    "path": "facts/ai-observability/tool.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"slug: a\nslug: b\n").decode(),
                    "patch": _git_unified_patch(BASE_TOOL_YAML, "slug: a\nslug: b\n"),
                }
            ),
            True,
            "invalid_facts_schema",
        ),
        (
            "resurrected_retired_code",
            lambda files: _append_codes_edit(
                files,
                {
                    "prefix": "AIO",
                    "codes": ["AIO-CH-01"],
                    "leafCodes": ["AIO-API-F-0009", "AIO-API-F-0018", "AIO-API-F-0042"],
                    "retired": {},
                    "retiredLeaves": {},
                },
            ),
            True,
            "code_resurrected",
        ),
        (
            "silent_code_drop_without_tombstone",
            lambda files: _append_codes_edit(
                files,
                {
                    "prefix": "AIO",
                    "codes": ["AIO-CH-01"],
                    "leafCodes": ["AIO-API-F-0018"],
                    "retired": {},
                    "retiredLeaves": yaml.safe_load(BASE_CODES_YAML)["retiredLeaves"],
                },
            ),
            True,
            "silent_code_drop",
        ),
        (
            "non_monotonic_code_mint",
            lambda files: _append_codes_edit(
                files,
                {
                    "prefix": "AIO",
                    "codes": ["AIO-CH-01"],
                    "leafCodes": ["AIO-API-F-0018", "AIO-API-F-0020", "AIO-API-F-0042"],
                    "retired": {},
                    "retiredLeaves": yaml.safe_load(BASE_CODES_YAML)["retiredLeaves"],
                },
            ),
            True,
            "non_monotonic_code_mint",
        ),
        (
            "dangling_docsmap_fact_reference",
            lambda files: _append_docsmap_edit(
                files,
                {
                    "product": "ai-observability",
                    "pages": {
                        "contents/docs/ai-engineering/observability.mdx": {
                            "pieces": [
                                {
                                    "claimId": "CLM-ai-obs-003",
                                    "line": 9,
                                    "endLine": 9,
                                    "state": "fresh",
                                    "text": "Bad ref",
                                    "facts": ["AIO-API-F-9999"],
                                    "crossFacts": [],
                                }
                            ]
                        }
                    },
                },
            ),
            True,
            "dangling_fact_reference",
        ),
        (
            "outcome_mismatch_missing_writer_change",
            lambda files: _append_valid_api_update(files),
            False,
            "manifest_outcome_mismatch",
        ),
    ],
)
def test_facts_guard_refuses_every_attack_vector(
    attack_name: str,
    mutator: Callable[[list[dict]], None],
    has_writer_change: bool,
    expected_refusal: str,
) -> None:
    files: list[dict] = []
    mutator(files)
    raw = _make_manifest_bytes(branch_outcome="facts_and_docs", files=files)
    with pytest.raises(FactsChangeRefused) as exc_info:
        manifest = parse_facts_change(raw)
        guard_facts_change(
            manifest,
            expected_product="ai-observability",
            product_prefix="AIO",
            tree=_base_facts_tree(),
            seam_codes=frozenset({"TRC-API-F-0019"}),
            has_writer_change=has_writer_change,
        )
    assert exc_info.value.reason == expected_refusal, attack_name


def _append_codes_edit(files: list[dict], new_codes_obj: dict) -> None:
    head = yaml.safe_dump(new_codes_obj, sort_keys=False)
    files.append(
        {
            "path": "facts/ai-observability/codes.yml",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode("utf-8")).decode("ascii"),
            "patch": _git_unified_patch(BASE_CODES_YAML, head),
        }
    )


def _append_docsmap_edit(files: list[dict], new_docsmap_obj: dict) -> None:
    head = json.dumps(new_docsmap_obj, indent=2) + "\n"
    files.append(
        {
            "path": "facts/ai-observability/docsmap.json",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode("utf-8")).decode("ascii"),
            "patch": _git_unified_patch(BASE_DOCSMAP_JSON, head),
        }
    )


def _append_valid_api_update(files: list[dict]) -> None:
    head = BASE_API_JSONL.replace("5 MB", "12 MB")
    files.append(
        {
            "path": "facts/ai-observability/facts/api.jsonl",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode("utf-8")).decode("ascii"),
            "patch": _git_unified_patch(BASE_API_JSONL, head),
        }
    )


def test_facts_guard_accepts_valid_monotonic_mint_and_facts_only_manifest() -> None:
    files: list[dict] = []
    _append_valid_api_update(files)
    new_codes = yaml.safe_load(BASE_CODES_YAML)
    new_codes["leafCodes"].append("AIO-API-F-0043")
    _append_codes_edit(files, new_codes)

    raw = _make_manifest_bytes(branch_outcome="facts_only", files=files)
    manifest = parse_facts_change(raw)
    changed = guard_facts_change(
        manifest,
        expected_product="ai-observability",
        product_prefix="AIO",
        tree=_base_facts_tree(),
        seam_codes=frozenset({"TRC-API-F-0019"}),
        has_writer_change=False,
    )
    assert len(changed) == 2


# --- 6. Two-repo `PublishWorkflow`: `>1 MiB` blob commit, `partial_failed` recovery, and cross-linking ---


def test_server_commit_uploads_blobs_over_1_mib_before_creating_tree() -> None:
    # Verify our PR 4 contract gate first so PR 1 fails cleanly on NotImplementedError.
    cfg_check = is_derived_knowledge_enabled(None, facts_repository="PostHog/context-mill")
    assert cfg_check is False

    large_json = b'{"row": "' + (b"x" * 1_100_000) + b'"}\n'
    small_yml = b"prefix: AIO\n"
    change = WriterChange(
        written={
            "facts/ai-observability/docsmap.json": large_json,
            "facts/ai-observability/tool.yml": small_yml,
        },
        deleted=frozenset(),
        patches={},
    )

    calls: list[tuple[str, str, dict | None]] = []

    def fake_api_request(method: str, path: str, **kwargs: object) -> MagicMock:
        json_body = kwargs.get("json_body")
        calls.append((method, path, json_body if isinstance(json_body, dict) else None))
        if method == "GET" and path.endswith("/git/commits/" + "b" * 40):
            return MagicMock(status_code=200, json=MagicMock(return_value={"tree": {"sha": "t" * 40}}))
        if method == "POST" and path.endswith("/git/blobs"):
            return MagicMock(status_code=201, json=MagicMock(return_value={"sha": "blobsha123"}))
        if method == "POST" and path.endswith("/git/trees"):
            return MagicMock(status_code=201, json=MagicMock(return_value={"sha": "newtree456"}))
        if method == "POST" and path.endswith("/git/commits"):
            return MagicMock(status_code=201, json=MagicMock(return_value={"sha": "newcommit789"}))
        raise AssertionError(f"Unexpected call: {method} {path}")

    github = MagicMock(spec=GitHubIntegration)
    github.api_request.side_effect = fake_api_request

    commit = build_commit(
        github,
        "PostHog/context-mill",
        change,
        "b" * 40,
        message="facts(ai-observability): update register",
    )
    assert commit.sha == "newcommit789"
    blob_calls = [c for c in calls if c[1].endswith("/git/blobs")]
    assert len(blob_calls) == 1
    assert blob_calls[0][2] is not None
    assert blob_calls[0][2]["encoding"] == "base64"

    tree_calls = [c for c in calls if c[1].endswith("/git/trees")]
    assert len(tree_calls) == 1
    tree_entries = tree_calls[0][2]["tree"]  # type: ignore[index]
    by_path = {entry["path"]: entry for entry in tree_entries}
    assert by_path["facts/ai-observability/docsmap.json"]["sha"] == "blobsha123"
    assert "content" not in by_path["facts/ai-observability/docsmap.json"]
    assert by_path["facts/ai-observability/tool.yml"]["content"] == "prefix: AIO\n"


async def test_two_repo_publish_workflow_partial_failed_and_idempotent_cross_linked_recovery() -> None:
    task_id = UUID("019384a0-0000-7000-8000-000000000010")
    run_id = UUID("019384a1-0000-7000-8000-000000000011")
    team_id = 2

    req = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        dedupe_id="knowledge_writer:repo_merge:PostHog.posthog#144820",
        source_url="https://github.com/PostHog/posthog/pull/144820",
        change_kind=DocsChangeKind.UPDATE,
        evidence="Raised AI capture limit to 12 MB.",
        suggested_page_urls=("https://posthog.com/docs/ai-engineering/observability",),
        trigger_instructions="",
        source_repository="PostHog/posthog",
        source_commit_sha="3" * 40,
        source_author_login="octocat",
    )

    files: list[dict] = []
    _append_valid_api_update(files)
    facts_raw = _make_manifest_bytes(branch_outcome="facts_and_docs", files=files)

    new_doc_text = "AI events support payloads up to 12 MB by default.\n"
    old_doc_text = "AI events support payloads up to 5 MB by default.\n"
    writer_raw = json.dumps(
        {
            "written": {
                "contents/docs/ai-engineering/observability.mdx": base64.b64encode(new_doc_text.encode()).decode()
            },
            "deleted": [],
            "patches": {
                "contents/docs/ai-engineering/observability.mdx": _git_unified_patch(old_doc_text, new_doc_text)
            },
            "enforcers": [],
        }
    ).encode("utf-8")

    task_state: dict[str, object] = {
        REQUEST_STATE_KEY: request_json.dump_python(
            req,
            mode="json",
            exclude={"docs_content_root", "source_repository", "source_commit_sha", "source_author_login"},
        ),
        SOURCE_CHANGE_STATE_KEY: source_change_json.dump_python(
            SourceChange(repository="PostHog/posthog", commit_sha="3" * 40, author_login="octocat"),
            mode="json",
        ),
        BASE_SHA_STATE_KEY: "d" * 40,
        HEAD_BRANCH_STATE_KEY: "knowledge-writer/docs-abcdef012345",
        "knowledge_writer_product_slug": "ai-observability",
        "knowledge_writer_facts_base_sha": "f" * 40,
        "knowledge_writer_facts_head_branch": "knowledge-writer/facts-ai-observability-abcdef012345",
        PULL_REQUEST_STATE_KEY: None,
        FACTS_PULL_REQUEST_STATE_KEY: None,
        PULL_REQUEST_FAILURE_STATE_KEY: None,
    }

    run_dto = MagicMock(spec=TaskRunDTO)
    run_dto.id = run_id
    run_dto.task_id = task_id
    run_dto.task_origin_product = tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER
    run_dto.artifacts = [
        {
            "name": FACTS_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://facts-change",
            "uploaded_at": "2026-12-02T12:00:00Z",
        },
        {
            "name": WRITER_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://writer-change",
            "uploaded_at": "2026-12-02T12:00:01Z",
        },
    ]

    writer_cfg = WriterSettings(
        team_id=team_id,
        user_id=1,
        docs_repository="PostHog/posthog.com",
        source_repositories=("PostHog/posthog",),
        docs_paths=("contents/docs",),
    )

    fail_docs_pr = {"active": True}
    facts_pr_creates: list[str] = []
    docs_pr_creates: list[str] = []
    patched_bodies: list[tuple[str, str]] = []

    def fake_create_pr(repo_short: str, *, title: str, body: str, head_branch: str, draft: bool) -> dict:
        if repo_short == "context-mill":
            facts_pr_creates.append(head_branch)
            return {
                "success": True,
                "pr_number": 101,
                "pr_url": "https://github.com/PostHog/context-mill/pull/101",
            }
        if fail_docs_pr["active"]:
            return {"success": False, "status_code": 500, "error": "GitHub 500"}
        docs_pr_creates.append(head_branch)
        assert COMPANION_PR_START in body
        assert "https://github.com/PostHog/context-mill/pull/101" in body
        return {
            "success": True,
            "pr_number": 202,
            "pr_url": "https://github.com/PostHog/posthog.com/pull/202",
        }

    def fake_api_request(method: str, path: str, **kwargs: object) -> MagicMock:
        if method == "PATCH" and "/pulls/101" in path:
            body_dict = kwargs["json_body"]
            assert isinstance(body_dict, dict)
            patched_bodies.append((path, str(body_dict["body"])))
            return MagicMock(status_code=200, json=MagicMock(return_value={"number": 101}))
        if method == "GET" and "/git/commits/" in path:
            return MagicMock(status_code=200, json=MagicMock(return_value={"tree": {"sha": "t" * 40}}))
        if method == "POST" and path.endswith("/git/trees"):
            return MagicMock(status_code=201, json=MagicMock(return_value={"sha": "tree1"}))
        if method == "POST" and path.endswith("/git/commits"):
            return MagicMock(status_code=201, json=MagicMock(return_value={"sha": "commit1"}))
        if method == "POST" and path.endswith("/git/refs"):
            return MagicMock(status_code=201, json=MagicMock(return_value={"ref": "refs/heads/ok"}))
        if method == "GET" and "/pulls/101" in path:
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={"number": 101, "body": "Facts PR body"}),
            )
        return MagicMock(status_code=200, json=MagicMock(return_value={}))

    fake_github = MagicMock(spec=GitHubIntegration)
    fake_github.create_pull_request.side_effect = fake_create_pr
    fake_github.api_request.side_effect = fake_api_request
    fake_github.request_pull_request_reviews.return_value = {"success": True, "requested_reviewers": ["octocat"]}

    docs_base_tree = BaseTree(
        entries={
            "contents": BaseEntry(mode=0o040000, oid="d1"),
            "contents/docs": BaseEntry(mode=0o040000, oid="d2"),
            "contents/docs/ai-engineering": BaseEntry(mode=0o040000, oid="d3"),
            "contents/docs/ai-engineering/observability.mdx": BaseEntry(mode=REGULAR_FILE_MODE, oid="f1"),
        },
        texts={"contents/docs/ai-engineering/observability.mdx": old_doc_text},
    )

    def fake_base_tree(_gh: object, repo: str, _sha: str, _paths: object, **_kw: object) -> BaseTree:
        return _base_facts_tree() if repo == "PostHog/context-mill" else docs_base_tree

    def fake_read_artifact(
        _run_id: object, _task_id: object, _team_id: int, *, storage_path: str
    ) -> tuple[bytes, dict, None]:
        if storage_path == "s3://facts-change":
            return facts_raw, {}, None
        return writer_raw, {}, None

    def fake_update_state(
        _tid: object, _team_id: int, key: str, updater: Callable[[object], tuple[object, None]]
    ) -> None:
        new_val, _ = updater(task_state.get(key))
        task_state[key] = new_val

    with (
        patch("products.knowledge_writer.backend.logic.pull_requests.docs_github", return_value=fake_github),
        patch("products.knowledge_writer.backend.logic.pull_requests.base_tree", side_effect=fake_base_tree),
        patch("products.knowledge_writer.backend.logic.server_commit.docs_branch_head", return_value="f" * 40),
        patch("products.knowledge_writer.backend.logic.pull_requests.open_pull_requests_flag_state", return_value=True),
        patch("products.knowledge_writer.backend.logic.pull_requests.author_opt_in_state", return_value=True),
        patch(
            "products.knowledge_writer.backend.logic.pull_requests.github_app_login", return_value="posthog-app[bot]"
        ),
        patch("products.knowledge_writer.backend.logic.pull_requests.ground_draft") as mock_ground,
        patch(
            "products.knowledge_writer.backend.logic.pull_requests.Team.objects.get", return_value=SimpleNamespace(id=2)
        ),
        patch("products.tasks.backend.facade.api.get_task_run", return_value=run_dto),
        patch(
            "products.tasks.backend.facade.api.read_task_state_entry", side_effect=lambda _t, _tm, k: task_state.get(k)
        ),
        patch("products.tasks.backend.facade.api.update_task_state_entry", side_effect=fake_update_state),
        patch("products.tasks.backend.facade.api.read_task_run_artifact", side_effect=fake_read_artifact),
        patch("products.knowledge_writer.backend.settings.writer_settings", return_value=writer_cfg),
        patch.dict(os.environ, {"KNOWLEDGE_WRITER_FACTS_REPOSITORY": "PostHog/context-mill"}, clear=False),
    ):
        mock_ground.return_value = GroundingResult(ran=True, unsupported_lines=())

        # Step 1: final-attempt docs PR 500 -> leaves context-mill PR #101 open and records `partial_failed`!
        step1 = publish_two_repo_change(
            run_dto,
            team_id=team_id,
            writer=writer_cfg,
            facts_repository="PostHog/context-mill",
            is_final_attempt=True,
        )
        assert step1.stage == "partial_failed"
        assert step1.facts_pull_request == WriterPullRequest(
            number=101,
            url="https://github.com/PostHog/context-mill/pull/101",
            head_branch="knowledge-writer/facts-ai-observability-abcdef012345",
        )
        assert step1.docs_pull_request is None
        assert task_state[PUBLISH_STAGE_STATE_KEY] == "partial_failed"
        assert len(facts_pr_creates) == 1

        # Step 2: clear fault and retry via Temporal `PublishWorkflow` -> reuses PR #101, opens PR #202, cross-links!
        fail_docs_pr["active"] = False
        watched_prs: list[tuple[str, int]] = []

        async def fake_start_pr_wf(_client: object, pr_inputs: PullRequestInputs) -> None:
            watched_prs.append((pr_inputs.repository, pr_inputs.pull_request_number))

        with (
            patch(
                "products.knowledge_writer.backend.temporal.publish_workflow.relaunch_run_without_base",
                return_value=False,
            ),
            patch(
                "products.knowledge_writer.backend.temporal.publish_workflow.drain_legacy_held_requests",
                return_value=None,
            ),
            patch(
                "products.knowledge_writer.backend.temporal.publish_workflow.start_pull_request_workflow",
                side_effect=fake_start_pr_wf,
            ),
        ):
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue="test-kw-publish",
                    workflows=[PublishWorkflow],
                    activities=[
                        publish_docs_pull_request_activity,
                        settle_publication_activity,
                        start_held_requests_activity,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    await env.client.execute_workflow(
                        PublishWorkflow.run,
                        PublishInputs(task_run_id=str(run_id), team_id=team_id),
                        id="test-two-repo-publish-recovery",
                        task_queue="test-kw-publish",
                    )

        assert len(facts_pr_creates) == 1, "Retry must reuse existing context-mill PR without opening a second one"
        assert len(docs_pr_creates) == 1
        assert task_state[PUBLISH_STAGE_STATE_KEY] == "published"
        assert len(patched_bodies) == 1
        assert "https://github.com/PostHog/posthog.com/pull/202" in patched_bodies[0][1]
        assert set(watched_prs) == {("PostHog/context-mill", 101), ("PostHog/posthog.com", 202)}
