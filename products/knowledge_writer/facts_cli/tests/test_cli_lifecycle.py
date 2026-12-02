"""Lifecycle, role-separation, batch `--stdin`, and exit-code contract tests for `facts`."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

import yaml

from products.knowledge_writer.facts_cli.cli import run_cli

from .conftest import write_sample_aio_workspace


def test_query_filters_by_surface_state_and_limit_in_json_and_human_modes(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)

    res = run_cli(
        ["--product", "ai-observability", "--json", "query", "session_id trace", "--surface", "api", "--limit", "3"],
        env=ws.env,
    )
    assert res.exit_code == 0
    assert res.stderr == ""
    payload = json.loads(res.stdout)
    assert len(payload["matches"]) >= 1
    top = payload["matches"][0]
    assert top["code"] == "AIO-API-F-0061"
    assert top["state"] == "fresh"
    assert top["surface"] == "api"
    assert top["flag"] is None
    assert top["pins"][0]["symbol"] == "TraceQueryRunner"

    human_res = run_cli(["query", "session_id trace", "--state", "fresh"], env=ws.env)
    assert human_res.exit_code == 0
    assert "AIO-API-F-0061" in human_res.stdout


def test_impact_returns_bound_pages_claims_and_adjacent_seams(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)

    res = run_cli(["--product", "ai-observability", "--json", "impact", "AIO-API-F-0042"], env=ws.env)
    assert res.exit_code == 0
    assert res.stderr == ""
    data = json.loads(res.stdout)
    assert len(data["pages"]) == 1
    assert data["pages"][0]["page"] == "contents/docs/ai-engineering/observability.mdx"
    claim_ids = [c["claimId"] for c in data["pages"][0]["claims"]]
    assert "CLM-ai-obs-003" in claim_ids
    assert data["seams"] == [
        {
            "product": "tracing",
            "code": "TRC-API-F-0019",
            "summary": "Forwards AI span attributes to OTel ingestion.",
        }
    ]


def test_recheck_promotes_to_fresh_only_when_last_stale_claim_is_cleared_and_stale_fact_never_auto_refreshes(
    tmp_path: Path,
) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    # Add a second claim bound to AIO-API-F-0018 so we test clearing non-last vs last stale claim.
    docsmap_path = ws.facts_dir / "ai-observability" / "docsmap.json"
    docsmap = json.loads(docsmap_path.read_text(encoding="utf-8"))
    docsmap["pages"]["contents/docs/ai-engineering/observability.mdx"]["pieces"].append(
        {
            "claimId": "CLM-ai-obs-015",
            "line": 8,
            "endLine": 8,
            "state": "fresh",
            "text": "Every `$ai_generation` payload must be non-empty.",
            "headingPath": "Events and limits",
            "facts": ["AIO-API-F-0018"],
            "crossFacts": [],
        }
    )
    docsmap_path.write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")

    # Refactor `validate_ai_event` body (MD5 changes, quote still matches) AND change `AI_MAX_BYTES` (quote missing -> stale).
    (ws.source_dir / "rust/capture/src/ai.rs").write_text(
        "pub fn validate_ai_event(payload: &[u8]) -> bool {\n"
        '    let event_name = "$ai_generation";\n'
        "    let has_bytes = !payload.is_empty();\n"
        "    has_bytes && !event_name.is_empty()\n"
        "}\n",
        encoding="utf-8",
    )
    (ws.source_dir / "rust/capture/src/ai_limits.rs").write_text(
        "pub const AI_MAX_BYTES: usize = 12_000_000;\n",
        encoding="utf-8",
    )
    patch_file = tmp_path / "pr.patch"
    patch_file.write_text(
        "diff --git a/rust/capture/src/ai.rs b/rust/capture/src/ai.rs\n"
        "+    let has_bytes = !payload.is_empty();\n"
        "diff --git a/rust/capture/src/ai_limits.rs b/rust/capture/src/ai_limits.rs\n"
        "-pub const AI_MAX_BYTES: usize = 5_000_000;\n"
        "+pub const AI_MAX_BYTES: usize = 12_000_000;\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = run_cli(
        [
            "--product",
            "ai-observability",
            "--json",
            "check",
            "--repo",
            "posthog",
            "--commit",
            "4317d9ad",
            "--diff",
            str(patch_file),
        ],
        env=judge_env,
    )
    assert chk.exit_code == 0
    chk_data = json.loads(chk.stdout)
    assert chk_data["action"] == "triage"
    assert [f["code"] for f in chk_data["facts"]["recheck"]] == ["AIO-API-F-0018"]
    assert [f["code"] for f in chk_data["facts"]["stale"]] == ["AIO-API-F-0042"]
    assert set(chk_data["claims"]["stale"]) == {"CLM-ai-obs-014", "CLM-ai-obs-015", "CLM-ai-obs-003"}

    # Clearing first claim on AIO-API-F-0018 does NOT refresh AIO-API-F-0018 yet (CLM-ai-obs-015 is still stale).
    j1 = run_cli(
        [
            "--product",
            "ai-observability",
            "--json",
            "judge",
            "CLM-ai-obs-014",
            "--clear",
            "--reason",
            "First claim still holds.",
        ],
        env=judge_env,
    )
    assert j1.exit_code == 0
    j1_data = json.loads(j1.stdout)
    assert j1_data["prevState"] == "stale"
    assert j1_data["state"] == "fresh"
    assert j1_data["refreshedFacts"] == []

    # Clearing the LAST stale claim on AIO-API-F-0018 promotes AIO-API-F-0018 from recheck -> fresh!
    j2 = run_cli(
        [
            "--product",
            "ai-observability",
            "--json",
            "judge",
            "CLM-ai-obs-015",
            "--clear",
            "--reason",
            "Helper variable extraction only.",
        ],
        env=judge_env,
    )
    assert j2.exit_code == 0
    j2_data = json.loads(j2.stdout)
    assert j2_data["state"] == "fresh"
    assert j2_data["refreshedFacts"] == ["AIO-API-F-0018"]

    # Clearing a claim on a `stale` fact (quote missing) NEVER auto-refreshes the stale fact.
    j3 = run_cli(
        [
            "--product",
            "ai-observability",
            "--json",
            "judge",
            "CLM-ai-obs-003",
            "--clear",
            "--reason",
            "Testing stale fact non-promotion.",
        ],
        env=judge_env,
    )
    assert j3.exit_code == 0
    j3_data = json.loads(j3.stdout)
    assert j3_data["refreshedFacts"] == []
    q_stale = json.loads(
        run_cli(
            ["--product", "ai-observability", "--json", "query", "AI_MAX_BYTES", "--state", "stale"], env=judge_env
        ).stdout
    )
    assert [m["code"] for m in q_stale["matches"]] == ["AIO-API-F-0042"]


def test_full_writer_run_propose_edit_retire_bind_export_and_settle_merged_vs_closed(
    tmp_path: Path,
) -> None:
    ws = write_sample_aio_workspace(tmp_path)

    # Update limit to 12 MB, add net-new `resolve_otel_link`, delete `taggers.py`.
    (ws.source_dir / "rust/capture/src/ai_limits.rs").write_text(
        "pub const AI_MAX_BYTES: usize = 12_000_000;\n",
        encoding="utf-8",
    )
    otel_py = ws.source_dir / "products/ai_observability/backend/traces/otel_link.py"
    otel_py.parent.mkdir(parents=True, exist_ok=True)
    otel_py.write_text(
        'def resolve_otel_link(span_id: str) -> str | None:\n    return f"/traces/{span_id}"\n',
        encoding="utf-8",
    )
    (ws.source_dir / "products/ai_observability/backend/taggers.py").unlink()

    diff_path = tmp_path / "pr.patch"
    diff_path.write_text(
        "diff --git a/rust/capture/src/ai_limits.rs b/rust/capture/src/ai_limits.rs\n"
        "-pub const AI_MAX_BYTES: usize = 5_000_000;\n"
        "+pub const AI_MAX_BYTES: usize = 12_000_000;\n"
        "diff --git a/products/ai_observability/backend/traces/otel_link.py b/products/ai_observability/backend/traces/otel_link.py\n"
        "new file mode 100644\n"
        "+def resolve_otel_link(span_id: str) -> str | None:\n"
        "diff --git a/products/ai_observability/backend/taggers.py b/products/ai_observability/backend/taggers.py\n"
        "deleted file mode 100644\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = json.loads(
        run_cli(
            ["--json", "check", "--repo", "posthog", "--commit", "332cb4ac", "--diff", str(diff_path)],
            env=judge_env,
        ).stdout
    )
    assert chk["action"] == "triage"
    assert [f["code"] for f in chk["facts"]["stale"]] == ["AIO-API-F-0042"]
    assert [f["code"] for f in chk["facts"]["gone"]] == ["AIO-PY-F-0009"]
    assert "products/ai_observability/backend/traces/otel_link.py" in chk["unmappedFiles"]

    contradict = run_cli(
        ["--json", "judge", "CLM-ai-obs-003", "--contradicted", "--reason", "Payload limit raised to 12 MB."],
        env=judge_env,
    )
    assert contradict.exit_code == 0
    assert json.loads(contradict.stdout)["state"] == "contradicted"

    # Writer sandbox uses `FACTS_ROLE=writer` and `FACTS_RUN_ID=run-9f41a`.
    writer_env = {**ws.env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-9f41a"}

    edited = run_cli(
        [
            "--json",
            "edit",
            "AIO-API-F-0042",
            "--summary",
            "Caps default AI capture payload size at 12 MB.",
            "--pin",
            "posthog:rust/capture/src/ai_limits.rs#AI_MAX_BYTES",
            "--quote",
            "pub const AI_MAX_BYTES: usize = 12_000_000;",
        ],
        env=writer_env,
    )
    assert edited.exit_code == 0
    edit_data = json.loads(edited.stdout)
    assert edit_data["code"] == "AIO-API-F-0042"
    assert edit_data["prevState"] == "stale"
    assert edit_data["state"] == "updating"
    assert edit_data["runId"] == "run-9f41a"
    assert edit_data["affectedClaims"] == ["CLM-ai-obs-003"]

    # Propose mints strictly above retired `AIO-API-F-0108` -> `AIO-API-F-0109`.
    proposed = run_cli(
        [
            "--json",
            "propose",
            "--surface",
            "api",
            "--summary",
            "Links an AI trace step span ID to its OpenTelemetry trace view.",
            "--pin",
            "posthog:products/ai_observability/backend/traces/otel_link.py#resolve_otel_link",
            "--quote",
            "def resolve_otel_link(span_id: str) -> str | None:",
        ],
        env=writer_env,
    )
    assert proposed.exit_code == 0
    prop_data = json.loads(proposed.stdout)
    assert prop_data["code"] == "AIO-API-F-0109"
    assert prop_data["state"] == "proposed"
    assert prop_data["runId"] == "run-9f41a"

    # Retire `gone` tagger fact with `--replaced-by AIO-API-F-0109`.
    retired = run_cli(
        [
            "--json",
            "retire",
            "AIO-PY-F-0009",
            "--replaced-by",
            "AIO-API-F-0109",
            "--reason",
            "Legacy tagger endpoint removed in favor of OTel link resolver.",
        ],
        env=writer_env,
    )
    assert retired.exit_code == 0
    ret_data = json.loads(retired.stdout)
    assert ret_data == {
        "code": "AIO-PY-F-0009",
        "prevState": "gone",
        "state": "retired",
        "replacedBy": "AIO-API-F-0109",
        "unboundClaims": ["CLM-ai-obs-022"],
    }

    # Add new line to observability.mdx and bind it to `AIO-API-F-0109`.
    obs_mdx = ws.docs_dir / "contents/docs/ai-engineering/observability.mdx"
    obs_mdx.write_text(
        obs_mdx.read_text(encoding="utf-8") + "\nJump from any AI span directly to its OpenTelemetry trace.\n",
        encoding="utf-8",
    )
    bound = run_cli(
        [
            "--json",
            "bind",
            "contents/docs/ai-engineering/observability.mdx",
            "--line",
            "15",
            "--codes",
            "AIO-API-F-0109",
        ],
        env=writer_env,
    )
    assert bound.exit_code == 0
    bind_data = json.loads(bound.stdout)
    assert bind_data["state"] == "unbound"
    assert bind_data["pendingRunId"] == "run-9f41a"
    assert bind_data["codes"] == ["AIO-API-F-0109"]
    new_claim_id = bind_data["claimId"]

    staged_out = tmp_path / "context-mill" / ".git" / "facts-change.json"
    exported = run_cli(["--json", "export", "--out", str(staged_out)], env=writer_env)
    assert exported.exit_code == 0
    exp_data = json.loads(exported.stdout)
    assert exp_data["runId"] == "run-9f41a"
    assert exp_data["proposed"] == ["AIO-API-F-0109"]
    assert exp_data["updating"] == ["AIO-API-F-0042"]
    assert exp_data["retired"] == ["AIO-PY-F-0009"]
    assert exp_data["bindings"] == [new_claim_id]
    assert staged_out.is_file()

    # Snapshot workspace into a second directory so we test BOTH `--closed` and `--merged` outcomes.
    closed_dir = tmp_path / "closed-copy"
    shutil.copytree(tmp_path / "context-mill", closed_dir / "context-mill")
    shutil.copytree(ws.docs_dir, closed_dir / "posthog.com")
    shutil.copytree(ws.source_dir, closed_dir / "posthog")

    # 1) `--merged` outcome on original workspace:
    server_env = {**ws.env, "FACTS_ROLE": "server"}
    settled_merged = run_cli(
        ["--json", "settle", "run-9f41a", "--pr", "23110", "--merged", "--staged", str(staged_out)],
        env=server_env,
    )
    assert settled_merged.exit_code == 0
    merged_data = json.loads(settled_merged.stdout)
    assert merged_data["runId"] == "run-9f41a"
    assert merged_data["pr"] == 23110
    assert merged_data["outcome"] == "merged"
    assert {"code": "AIO-API-F-0042", "from": "updating", "to": "fresh"} in merged_data["facts"]
    assert {"code": "AIO-API-F-0109", "from": "proposed", "to": "fresh"} in merged_data["facts"]
    assert {"claimId": "CLM-ai-obs-003", "from": "contradicted", "to": "fresh"} in merged_data["claims"]
    assert {"claimId": new_claim_id, "from": "unbound", "to": "fresh"} in merged_data["claims"]
    assert merged_data["codeReferencedHash"] == "332cb4ac"

    # 2) `--closed` outcome on copied workspace:
    closed_server_env = {
        "FACTS_PRODUCT": "ai-observability",
        "FACTS_REPO_DIR": str(closed_dir / "context-mill"),
        "DOCS_REPO_DIR": str(closed_dir / "posthog.com"),
        "SOURCE_REPO_DIR": str(closed_dir / "posthog"),
        "FACTS_ROLE": "server",
    }
    closed_staged = closed_dir / "context-mill" / ".git" / "facts-change.json"
    settled_closed = run_cli(
        ["--json", "settle", "run-9f41a", "--pr", "23110", "--closed", "--staged", str(closed_staged)],
        env=closed_server_env,
    )
    assert settled_closed.exit_code == 0
    closed_data = json.loads(settled_closed.stdout)
    assert closed_data["outcome"] == "closed"
    assert {"code": "AIO-API-F-0042", "from": "updating", "to": "stale"} in closed_data["facts"]
    assert {"code": "AIO-API-F-0109", "from": "proposed", "to": "retired"} in closed_data["facts"]
    assert {"code": "AIO-PY-F-0009", "from": "gone", "to": "retired"} in closed_data["facts"]
    assert {"claimId": "CLM-ai-obs-003", "from": "contradicted", "to": "stale"} in closed_data["claims"]
    assert closed_data["codeReferencedHash"] is None

    # `AIO-PY-F-0009` stays retired AND its burned `--replaced-by AIO-API-F-0109` is cleared to None!
    closed_codes = yaml.safe_load(
        (closed_dir / "context-mill" / "facts" / "ai-observability" / "codes.yml").read_text()
    )
    assert "AIO-PY-F-0009" in closed_codes["retiredLeaves"]
    assert closed_codes["retiredLeaves"]["AIO-PY-F-0009"].get("replacedBy") is None
    assert "AIO-API-F-0109" in closed_codes["retiredLeaves"]

    # Subsequent propose on the closed workspace mints `AIO-API-F-0110` (burned `0109` is NEVER reused).
    closed_writer_env = {**closed_server_env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-next"}
    next_prop = run_cli(
        [
            "--json",
            "propose",
            "--surface",
            "api",
            "--summary",
            "Retry OTel link fact on subsequent run.",
            "--pin",
            "posthog:products/ai_observability/backend/traces/otel_link.py#resolve_otel_link",
            "--quote",
            "def resolve_otel_link(span_id: str) -> str | None:",
        ],
        env=closed_writer_env,
    )
    assert next_prop.exit_code == 0
    assert json.loads(next_prop.stdout)["code"] == "AIO-API-F-0110"


def test_retire_blocks_live_symbol_unless_force_or_replaced_by(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    writer_env = {**ws.env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-ret"}

    # `list_legacy_taggers` still exists in `taggers.py` at HEAD -> exit 1 without --force or --replaced-by.
    blocked = run_cli(
        ["--json", "retire", "AIO-PY-F-0009", "--reason", "Trying to retire while symbol still exists."],
        env=writer_env,
    )
    assert blocked.exit_code == 1
    assert blocked.stderr != ""

    # Passing `--force` allows retiring a fact whose symbol still exists.
    forced = run_cli(
        ["--json", "retire", "AIO-PY-F-0009", "--force", "--reason", "Superseded by server-side pipeline."],
        env=writer_env,
    )
    assert forced.exit_code == 0
    assert json.loads(forced.stdout)["state"] == "retired"


@pytest.mark.parametrize(
    "role, command_argv",
    [
        ("writer", ["judge", "CLM-ai-obs-014", "--clear", "--reason", "writer must not judge"]),
        ("writer", ["groom", "CLM-ai-obs-031", "--clear", "--reason", "writer must not groom"]),
        ("writer", ["check", "--repo", "posthog"]),
        ("writer", ["settle", "run-1", "--pr", "1", "--merged", "--staged", "x.json"]),
        (
            "judge",
            ["propose", "--run", "r1", "--surface", "api", "--summary", "x", "--pin", "posthog:a.py#f", "--quote", "x"],
        ),
        ("judge", ["edit", "AIO-API-F-0018", "--run", "r1", "--summary", "x"]),
        ("judge", ["retire", "AIO-PY-F-0009", "--force", "--reason", "x"]),
        ("judge", ["export", "--run", "r1", "--out", "out.json"]),
        ("judge", ["settle", "run-1", "--pr", "1", "--merged", "--staged", "x.json"]),
        (
            "server",
            ["propose", "--run", "r1", "--surface", "api", "--summary", "x", "--pin", "posthog:a.py#f", "--quote", "x"],
        ),
        ("server", ["judge", "CLM-ai-obs-014", "--clear", "--reason", "server must not judge"]),
    ],
)
def test_role_separation_blocks_forbidden_commands_with_exit_code_1(
    tmp_path: Path, role: str, command_argv: list[str]
) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    res = run_cli(["--product", "ai-observability", "--json", *command_argv], env={**ws.env, "FACTS_ROLE": role})
    assert res.exit_code == 1
    assert res.stderr != ""


def test_stdin_batch_payloads_for_propose_edit_bind_and_groom(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path)

    # Human edits observability.mdx line 13 so CLM-ai-obs-031 flips to unverified_human on check.
    obs_path = ws.docs_dir / "contents/docs/ai-engineering/observability.mdx"
    obs_path.write_text(
        obs_path.read_text(encoding="utf-8").replace(
            "Groups AI generations under `$ai_trace_id` and optional `$ai_session_id`.",
            "Groups AI generations by `$ai_trace_id` and optional `$ai_session_id` session key.",
        ),
        encoding="utf-8",
    )
    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk_human = json.loads(
        run_cli(["--json", "check", "--repo", "posthog.com", "--commit", "7bc901e2"], env=judge_env).stdout
    )
    assert chk_human["claims"]["unverifiedHuman"] == ["CLM-ai-obs-031"]

    # Batch `groom --stdin`
    groom_res = run_cli(
        ["--json", "groom", "--stdin"],
        stdin_text=json.dumps(
            {
                "verdicts": [
                    {
                        "claimId": "CLM-ai-obs-031",
                        "verdict": "clear",
                        "reason": "Matches AIO-API-F-0061 ($ai_session_id grouping).",
                    }
                ]
            }
        ),
        env=judge_env,
    )
    assert groom_res.exit_code == 0
    assert json.loads(groom_res.stdout)["verdicts"][0]["state"] == "fresh"

    # Batch `propose --run <id> --stdin`
    writer_env = {**ws.env, "FACTS_ROLE": "writer"}
    prop_res = run_cli(
        ["--json", "propose", "--run", "run-batch", "--stdin"],
        stdin_text=json.dumps(
            {
                "facts": [
                    {
                        "surface": "api",
                        "summary": "Validates non-empty AI capture payload bytes.",
                        "pins": [
                            {
                                "repo": "posthog",
                                "path": "rust/capture/src/ai.rs",
                                "symbol": "validate_ai_event",
                                "quote": "!payload.is_empty()",
                            }
                        ],
                    }
                ]
            }
        ),
        env=writer_env,
    )
    assert prop_res.exit_code == 0
    minted_code = json.loads(prop_res.stdout)["facts"][0]["code"]
    assert minted_code == "AIO-API-F-0109"

    # Batch `edit --run <id> --stdin` (first make AIO-API-F-0042 stale/recheck)
    (ws.source_dir / "rust/capture/src/ai_limits.rs").write_text(
        "pub const AI_MAX_BYTES: usize = 8_000_000;\n", encoding="utf-8"
    )
    run_cli(["--json", "check", "--repo", "posthog", "--commit", "c2"], env=judge_env)
    edit_res = run_cli(
        ["--json", "edit", "--run", "run-batch", "--stdin"],
        stdin_text=json.dumps(
            {
                "edits": [
                    {
                        "code": "AIO-API-F-0042",
                        "summary": "Caps default AI capture payload size at 8 MB.",
                        "pins": [
                            {
                                "repo": "posthog",
                                "path": "rust/capture/src/ai_limits.rs",
                                "symbol": "AI_MAX_BYTES",
                                "quote": "pub const AI_MAX_BYTES: usize = 8_000_000;",
                            }
                        ],
                    }
                ]
            }
        ),
        env=writer_env,
    )
    assert edit_res.exit_code == 0
    assert json.loads(edit_res.stdout)["edits"][0]["state"] == "updating"

    # Batch `bind <page> --run <id> --stdin` (including prose-backed binding)
    obs_path.write_text(obs_path.read_text(encoding="utf-8") + "\nSpec-only retention guarantee.\n", encoding="utf-8")
    bind_res = run_cli(
        ["--json", "bind", "contents/docs/ai-engineering/observability.mdx", "--run", "run-batch", "--stdin"],
        stdin_text=json.dumps(
            {
                "bindings": [
                    {"line": 15, "prose": "rfc-2026-11-16#retention"},
                    {"claimId": "CLM-ai-obs-014", "codes": ["AIO-API-F-0018", minted_code]},
                ]
            }
        ),
        env=writer_env,
    )
    assert bind_res.exit_code == 0
    bindings_out = json.loads(bind_res.stdout)["bindings"]
    assert bindings_out[0]["state"] == "prose-backed"
    assert bindings_out[1]["pendingRunId"] == "run-batch"


@pytest.mark.parametrize(
    "bad_argv, bad_stdin, expected_exit",
    [
        (["--product", "ai-observability", "unknown-cmd"], None, 2),
        (["--product", "ai-observability", "propose", "--bogus-flag"], None, 2),
        (
            ["--product", "ai-observability", "judge", "CLM-ai-obs-014", "--clear", "--contradicted", "--reason", "x"],
            None,
            2,
        ),
        (
            [
                "--product",
                "ai-observability",
                "settle",
                "run-1",
                "--pr",
                "1",
                "--merged",
                "--closed",
                "--staged",
                "x.json",
            ],
            None,
            2,
        ),
        (["--product", "ai-observability", "propose", "--run", "r1", "--stdin"], "{not valid json", 2),
        (
            [
                "--product",
                "ai-observability",
                "propose",
                "--run",
                "r1",
                "--surface",
                "api",
                "--summary",
                "Missing verbatim quote",
                "--pin",
                "posthog:rust/capture/src/ai.rs#validate_ai_event",
                "--quote",
                "THIS_QUOTE_DOES_NOT_EXIST_IN_SYMBOL",
            ],
            None,
            1,
        ),
    ],
)
def test_validation_and_usage_errors_return_deterministic_exit_codes(
    tmp_path: Path,
    bad_argv: list[str],
    bad_stdin: str | None,
    expected_exit: int,
) -> None:
    ws = write_sample_aio_workspace(tmp_path)
    res = run_cli(bad_argv, stdin_text=bad_stdin, env=ws.env)
    assert res.exit_code == expected_exit
    assert res.stderr != ""
