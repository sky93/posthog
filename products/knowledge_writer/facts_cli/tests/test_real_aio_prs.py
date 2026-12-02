"""End-to-end replay fixtures reproducing all 7 historical `PostHog/posthog` AIO PRs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import yaml

from products.knowledge_writer.facts_cli.cli import run_cli

from .conftest import SampleFactsEnv, md5_8


def _seed_aio_replay_workspace(tmp_path: Path) -> SampleFactsEnv:
    facts_dir = tmp_path / "context-mill" / "facts"
    docs_dir = tmp_path / "posthog.com"
    source_dir = tmp_path / "posthog"

    for sub in ("products", "ai-observability/facts", "seams/tracing", "seams/surveys"):
        (facts_dir / sub).mkdir(parents=True, exist_ok=True)
    (tmp_path / "context-mill" / ".git").mkdir(parents=True, exist_ok=True)
    (docs_dir / ".git").mkdir(parents=True, exist_ok=True)

    today_facade = (
        "from products.ai_observability.backend.today_highlights import get_today_highlights\n\n\n"
        "def fetch_aio_highlights(team_id: int) -> list[str]:\n"
        "    return get_today_highlights(team_id)\n"
    )
    today_impl = (
        "import logging\n\n"
        "logger = logging.getLogger(__name__)\n\n\n"
        "def get_today_highlights(team_id: int) -> list[str]:\n"
        '    return [f"highlight-{team_id}"]\n'
    )
    anthropic_yaml = "provider: anthropic\ntool_calls:\n  is: array\n  preserve_blocks: true\n"
    rust_limits = "pub const AI_MAX_EVENT_BYTES_DEFAULT: usize = 8_388_608;\n"
    py_limits = (
        "class AIEventLimits:\n"
        "    default_max_bytes: int = 8_388_608\n"
        "    heavy_properties: tuple[str, ...] = ('$ai_input', '$ai_output_choices')\n"
    )
    large_props_ts = "export const LARGE_AI_EVENT_PROPERTIES = [\n    '$ai_input',\n    '$ai_output_choices',\n];\n"
    taggers_api = "class TaggerViewSet:\n    def list(self, request):\n        return []\n"
    taggers_ui = "export function TaggerScene() {\n    return <div>Taggers</div>;\n}\n"
    mcp_tools = "taggers-list:\n  title: List AI prompt taggers\n  path: /api/projects/:id/ai/taggers/\n"

    src_files = {
        "products/ai_observability/backend/facade/today_highlights.py": today_facade,
        "products/ai_observability/backend/today_highlights.py": today_impl,
        "products/ai_observability/backend/logic/message_normalizer/default_recipes/anthropic.yaml": anthropic_yaml,
        "rust/capture/src/ai_event_limits.rs": rust_limits,
        "products/ai_observability/backend/ai_event_limits.py": py_limits,
        "nodejs/src/ingestion/pipelines/ai/large-ai-properties.ts": large_props_ts,
        "products/ai_observability/backend/api/taggers.py": taggers_api,
        "products/ai_observability/frontend/tags/TaggerScene.tsx": taggers_ui,
        "products/ai_observability/mcp/tools.yaml": mcp_tools,
    }
    for rel, text in src_files.items():
        target = source_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    doc_files = {
        "contents/docs/ai-observability/generations.mdx": (
            "---\ntitle: Generations\n---\n\n"
            "PostHog normalizes Anthropic `tool_calls` blocks across streaming and non-streaming messages.\n"
        ),
        "contents/docs/ai-observability/large-events.mdx": (
            "---\ntitle: Large events\n---\n\nPostHog AI capture accepts events up to **8MB** by default.\n"
        ),
        "contents/docs/ai-evals/taggers.mdx": (
            "---\ntitle: Taggers\n---\n\n"
            "Create and list prompt taggers from the web app, REST API, or `taggers-list` MCP tool.\n"
        ),
        "contents/docs/ai-observability/traces.mdx": (
            "---\ntitle: Traces\n---\n\nInspect nested LLM spans inside the AI trace waterfall.\n"
        ),
    }
    for rel, text in doc_files.items():
        target = docs_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    (facts_dir / "repos.yml").write_text(
        yaml.safe_dump(
            {"posthog": "d52a6ee9", "posthog.com": "d4844714", "codeReferencedHash": "d52a6ee9"},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (facts_dir / "products" / "ai-observability.yml").write_text(
        yaml.safe_dump(
            {
                "product": "ai-observability",
                "prefix": "AIO",
                "claim_prefix": "ai-obs",
                "code_width": 6,
                "docs_roots": ["contents/docs/ai-observability", "contents/docs/ai-evals"],
                "repo_prefixes": {
                    "posthog": [
                        "products/ai_observability/",
                        "products/llm_analytics/",
                        "rust/capture/src/ai_event_",
                        "nodejs/src/ingestion/pipelines/ai/",
                    ]
                },
                "required_seams": ["tracing", "surveys"],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (facts_dir / "ai-observability" / "tool.yml").write_text(
        yaml.safe_dump({"slug": "ai-observability", "prefix": "AIO", "use_cases": [], "chapters": []}, sort_keys=False),
        encoding="utf-8",
    )

    api_facts = [
        {
            "code": "AIO-API-F-000193",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Lists heavy AI event properties stripped on ingestion.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "nodejs/src/ingestion/pipelines/ai/large-ai-properties.ts",
                    "symbol": "LARGE_AI_EVENT_PROPERTIES",
                    "commit": "d52a6ee9",
                    "md5": md5_8(large_props_ts),
                    "quote": "'$ai_input',",
                }
            ],
        },
        {
            "code": "AIO-API-F-000649",
            "state": "fresh",
            "surface": "api",
            "kind": "limit",
            "summary": "Exposes Python AIEventLimits defaults for ingestion and evals.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/backend/ai_event_limits.py",
                    "symbol": "AIEventLimits",
                    "commit": "d52a6ee9",
                    "md5": md5_8(py_limits),
                    "quote": "class AIEventLimits:",
                }
            ],
        },
        {
            "code": "AIO-API-F-002072",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Exposes today highlights facade for AI observability.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/backend/facade/today_highlights.py",
                    "symbol": "fetch_aio_highlights",
                    "commit": "d52a6ee9",
                    "md5": md5_8(
                        "def fetch_aio_highlights(team_id: int) -> list[str]:\n    return get_today_highlights(team_id)"
                    ),
                    "quote": "return get_today_highlights(team_id)",
                }
            ],
        },
        {
            "code": "AIO-API-F-002353",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Normalizes Anthropic tool_calls wrapper blocks.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/backend/logic/message_normalizer/default_recipes/anthropic.yaml",
                    "symbol": "tool_calls",
                    "commit": "d52a6ee9",
                    "md5": md5_8("tool_calls:\n  is: array\n  preserve_blocks: true"),
                    "quote": "preserve_blocks: true",
                }
            ],
        },
        {
            "code": "AIO-API-F-003100",
            "state": "fresh",
            "surface": "api",
            "kind": "endpoint",
            "summary": "Lists prompt taggers via TaggerViewSet.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/backend/api/taggers.py",
                    "symbol": "TaggerViewSet",
                    "commit": "d52a6ee9",
                    "md5": md5_8(taggers_api),
                    "quote": "class TaggerViewSet:",
                }
            ],
        },
        {
            "code": "AIO-API-F-004208",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Computes daily AI observability highlight items.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/backend/today_highlights.py",
                    "symbol": "get_today_highlights",
                    "commit": "d52a6ee9",
                    "md5": md5_8(
                        'def get_today_highlights(team_id: int) -> list[str]:\n    return [f"highlight-{team_id}"]'
                    ),
                    "quote": "def get_today_highlights(team_id: int) -> list[str]:",
                }
            ],
        },
        {
            "code": "AIO-API-F-004283",
            "state": "fresh",
            "surface": "api",
            "kind": "limit",
            "summary": "Sets default maximum AI capture payload size to 8,388,608 bytes (8 MB).",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "rust/capture/src/ai_event_limits.rs",
                    "symbol": "AI_MAX_EVENT_BYTES_DEFAULT",
                    "commit": "d52a6ee9",
                    "md5": md5_8(rust_limits),
                    "quote": "pub const AI_MAX_EVENT_BYTES_DEFAULT: usize = 8_388_608;",
                }
            ],
        },
    ]
    ui_facts = [
        {
            "code": "AIO-UI-F-000501",
            "state": "fresh",
            "surface": "ui",
            "kind": "behavior",
            "summary": "Renders the Taggers management scene.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/frontend/tags/TaggerScene.tsx",
                    "symbol": "TaggerScene",
                    "commit": "d52a6ee9",
                    "md5": md5_8(taggers_ui),
                    "quote": "export function TaggerScene()",
                }
            ],
        }
    ]
    mcp_facts = [
        {
            "code": "AIO-MCP-F-000012",
            "state": "fresh",
            "surface": "mcp",
            "kind": "endpoint",
            "summary": "Exposes taggers-list MCP tool.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/mcp/tools.yaml",
                    "symbol": "taggers-list",
                    "commit": "d52a6ee9",
                    "md5": md5_8(mcp_tools),
                    "quote": "title: List AI prompt taggers",
                }
            ],
        }
    ]

    for surf, rows in (("api", api_facts), ("ui", ui_facts), ("mcp", mcp_facts)):
        (facts_dir / "ai-observability" / "facts" / f"{surf}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )

    all_leaf_codes = [r["code"] for r in [*api_facts, *ui_facts, *mcp_facts]]
    (facts_dir / "ai-observability" / "codes.yml").write_text(
        yaml.safe_dump(
            {
                "prefix": "AIO",
                "codes": ["AIO-CH-01"],
                "leafCodes": sorted(all_leaf_codes),
                "retired": {},
                "retiredLeaves": {
                    "AIO-API-F-004289": {
                        "surface": "api",
                        "kind": "limit",
                        "summary": "Legacy cap helper.",
                        "reason": "Retired before replay.",
                        "retiredAt": "2026-11-01",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    docsmap = {
        "product": "ai-observability",
        "pages": {
            "contents/docs/ai-observability/generations.mdx": {
                "pieces": [
                    {
                        "claimId": "CLM-ai-obs-101",
                        "line": 5,
                        "endLine": 5,
                        "state": "fresh",
                        "text": "PostHog normalizes Anthropic `tool_calls` blocks across streaming and non-streaming messages.",
                        "headingPath": "",
                        "facts": ["AIO-API-F-002353"],
                        "crossFacts": [],
                    }
                ]
            },
            "contents/docs/ai-observability/large-events.mdx": {
                "pieces": [
                    {
                        "claimId": "CLM-ai-obs-102",
                        "line": 5,
                        "endLine": 5,
                        "state": "fresh",
                        "text": "PostHog AI capture accepts events up to **8MB** by default.",
                        "headingPath": "",
                        "facts": ["AIO-API-F-004283", "AIO-API-F-000649"],
                        "crossFacts": ["TRC-API-F-0019"],
                    }
                ]
            },
            "contents/docs/ai-evals/taggers.mdx": {
                "pieces": [
                    {
                        "claimId": "CLM-ai-obs-103",
                        "line": 5,
                        "endLine": 5,
                        "state": "fresh",
                        "text": "Create and list prompt taggers from the web app, REST API, or `taggers-list` MCP tool.",
                        "headingPath": "",
                        "facts": ["AIO-API-F-003100", "AIO-UI-F-000501", "AIO-MCP-F-000012"],
                        "crossFacts": [],
                    }
                ]
            },
            "contents/docs/ai-observability/traces.mdx": {
                "pieces": [
                    {
                        "claimId": "CLM-ai-obs-104",
                        "line": 5,
                        "endLine": 5,
                        "state": "fresh",
                        "text": "Inspect nested LLM spans inside the AI trace waterfall.",
                        "headingPath": "",
                        "facts": [],
                        "crossFacts": ["TRC-API-F-0019"],
                    }
                ]
            },
        },
    }
    (facts_dir / "ai-observability" / "docsmap.json").write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")
    (facts_dir / "ai-observability" / "reach.json").write_text(
        json.dumps({"product": "ai-observability", "symbols": {}}, indent=2) + "\n", encoding="utf-8"
    )
    (facts_dir / "seams" / "tracing" / "facts.json").write_text(
        json.dumps(
            [
                {
                    "product": "tracing",
                    "code": "TRC-API-F-0019",
                    "surface": "api",
                    "summary": "Forwards AI span attributes to OTel ingestion.",
                }
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (facts_dir / "seams" / "surveys" / "facts.json").write_text("[]\n", encoding="utf-8")

    env = {
        "FACTS_PRODUCT": "ai-observability",
        "FACTS_REPO_DIR": str(tmp_path / "context-mill"),
        "DOCS_REPO_DIR": str(docs_dir),
        "SOURCE_REPO_DIR": str(source_dir),
    }
    return SampleFactsEnv(root=tmp_path, facts_dir=facts_dir, docs_dir=docs_dir, source_dir=source_dir, env=env)


def test_pr_145197_same_md5_import_refactor_bumps_tips_only(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    # Edit only imports at top of both today_highlights files + add an excluded test file.
    (ws.source_dir / "products/ai_observability/backend/facade/today_highlights.py").write_text(
        "from posthog.foundations.today import TodayContract\n"
        "from products.ai_observability.backend.today_highlights import get_today_highlights\n\n\n"
        "def fetch_aio_highlights(team_id: int) -> list[str]:\n"
        "    return get_today_highlights(team_id)\n",
        encoding="utf-8",
    )
    (ws.source_dir / "products/ai_observability/backend/today_highlights.py").write_text(
        "import logging\n"
        "from typing import Final\n\n"
        "logger: Final = logging.getLogger(__name__)\n\n\n"
        "def get_today_highlights(team_id: int) -> list[str]:\n"
        '    return [f"highlight-{team_id}"]\n',
        encoding="utf-8",
    )
    test_file = ws.source_dir / "products/ai_observability/backend/tests/test_today_highlights.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("def test_highlights():\n    assert True\n", encoding="utf-8")

    patch_path = tmp_path / "145197.patch"
    patch_path.write_text(
        "diff --git a/products/ai_observability/backend/facade/today_highlights.py b/products/ai_observability/backend/facade/today_highlights.py\n"
        "+from posthog.foundations.today import TodayContract\n"
        "diff --git a/products/ai_observability/backend/today_highlights.py b/products/ai_observability/backend/today_highlights.py\n"
        "+from typing import Final\n"
        "diff --git a/products/ai_observability/backend/tests/test_today_highlights.py b/products/ai_observability/backend/tests/test_today_highlights.py\n"
        "+def test_highlights():\n",
        encoding="utf-8",
    )

    res = run_cli(
        ["--json", "check", "--repo", "posthog", "--commit", "84ccc52d", "--diff", str(patch_path)],
        env={**ws.env, "FACTS_ROLE": "judge"},
    )
    assert res.exit_code == 0
    out = json.loads(res.stdout)
    assert out["action"] == "tip_bump_only"
    assert out["tipBumped"] == 2
    assert out["facts"] == {"recheck": [], "stale": [], "gone": [], "relocated": []}
    assert out["claims"] == {"stale": [], "unverifiedHuman": []}
    assert out["unmappedFiles"] == []


def test_pr_140429_unreleased_feature_flag_home_page_returns_noop(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    home_tsx = ws.source_dir / "products/ai_observability/frontend/AIObservabilityHome.tsx"
    home_tsx.parent.mkdir(parents=True, exist_ok=True)
    home_tsx.write_text(
        "export function AIObservabilityHome() {\n"
        "    if (!featureFlags[FEATURE_FLAGS.AI_OBSERVABILITY_HOME]) return null;\n"
        "    return <div>Home</div>;\n"
        "}\n",
        encoding="utf-8",
    )
    patch_path = tmp_path / "140429.patch"
    patch_path.write_text(
        "diff --git a/products/ai_observability/frontend/AIObservabilityHome.tsx b/products/ai_observability/frontend/AIObservabilityHome.tsx\n"
        "new file mode 100644\n"
        "+export function AIObservabilityHome() {\n"
        "+    if (!featureFlags[FEATURE_FLAGS.AI_OBSERVABILITY_HOME]) return null;\n",
        encoding="utf-8",
    )

    res = run_cli(
        ["--json", "check", "--repo", "posthog", "--commit", "8b810fe8", "--diff", str(patch_path)],
        env={**ws.env, "FACTS_ROLE": "judge"},
    )
    assert res.exit_code == 0
    out = json.loads(res.stdout)
    assert out["action"] == "noop"
    assert out["tipBumped"] == 0


def test_pr_145657_anthropic_recipe_recheck_clears_back_to_fresh_without_docs_pr(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    recipe_path = (
        ws.source_dir / "products/ai_observability/backend/logic/message_normalizer/default_recipes/anthropic.yaml"
    )
    recipe_path.write_text(
        "provider: anthropic\ntool_calls:\n  every:\n    exists: true\n  preserve_blocks: true\n",
        encoding="utf-8",
    )
    patch_path = tmp_path / "145657.patch"
    patch_path.write_text(
        "diff --git a/products/ai_observability/backend/logic/message_normalizer/default_recipes/anthropic.yaml "
        "b/products/ai_observability/backend/logic/message_normalizer/default_recipes/anthropic.yaml\n"
        "-  is: array\n"
        "+  every:\n"
        "+    exists: true\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = json.loads(
        run_cli(
            ["--json", "check", "--repo", "posthog", "--commit", "4317d9ad", "--diff", str(patch_path)], env=judge_env
        ).stdout
    )
    assert chk["action"] == "triage"
    assert [f["code"] for f in chk["facts"]["recheck"]] == ["AIO-API-F-002353"]
    assert chk["claims"]["stale"] == ["CLM-ai-obs-101"]

    judged = json.loads(
        run_cli(
            [
                "--json",
                "judge",
                "CLM-ai-obs-101",
                "--clear",
                "--reason",
                "Preserves Anthropic tool_calls with empty wrapper list; existing doc claim still holds.",
            ],
            env=judge_env,
        ).stdout
    )
    assert judged["state"] == "fresh"
    assert judged["refreshedFacts"] == ["AIO-API-F-002353"]


def test_pr_144820_rust_12mb_limit_stale_impact_contradicted_edit_export_and_settle_merged(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    (ws.source_dir / "rust/capture/src/ai_event_limits.rs").write_text(
        "pub const AI_MAX_EVENT_BYTES_DEFAULT: usize = 12_000_000;\n",
        encoding="utf-8",
    )
    patch_path = tmp_path / "144820.patch"
    patch_path.write_text(
        "diff --git a/rust/capture/src/ai_event_limits.rs b/rust/capture/src/ai_event_limits.rs\n"
        "-pub const AI_MAX_EVENT_BYTES_DEFAULT: usize = 8_388_608;\n"
        "+pub const AI_MAX_EVENT_BYTES_DEFAULT: usize = 12_000_000;\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = json.loads(
        run_cli(
            ["--json", "check", "--repo", "posthog", "--commit", "332cb4ac", "--diff", str(patch_path)], env=judge_env
        ).stdout
    )
    assert [f["code"] for f in chk["facts"]["stale"]] == ["AIO-API-F-004283"]
    assert chk["claims"]["stale"] == ["CLM-ai-obs-102"]

    imp = json.loads(run_cli(["--json", "impact", "AIO-API-F-004283"], env=judge_env).stdout)
    assert imp["pages"][0]["page"] == "contents/docs/ai-observability/large-events.mdx"
    assert imp["seams"] == [
        {
            "product": "tracing",
            "code": "TRC-API-F-0019",
            "summary": "Forwards AI span attributes to OTel ingestion.",
        }
    ]

    run_cli(
        [
            "--json",
            "judge",
            "CLM-ai-obs-102",
            "--contradicted",
            "--reason",
            "Default AI event cap raised from 8MB to 12MB.",
        ],
        env=judge_env,
    )

    writer_env = {**ws.env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-144820"}
    ed = json.loads(
        run_cli(
            [
                "--json",
                "edit",
                "AIO-API-F-004283",
                "--summary",
                "Sets default maximum AI capture payload size to 12,000,000 bytes (12 MB).",
                "--pin",
                "posthog:rust/capture/src/ai_event_limits.rs#AI_MAX_EVENT_BYTES_DEFAULT",
                "--quote",
                "pub const AI_MAX_EVENT_BYTES_DEFAULT: usize = 12_000_000;",
            ],
            env=writer_env,
        ).stdout
    )
    assert ed["state"] == "updating"
    assert ed["affectedClaims"] == ["CLM-ai-obs-102"]

    staged_file = tmp_path / "context-mill" / ".git" / "facts-change.json"
    exp = json.loads(run_cli(["--json", "export", "--out", str(staged_file)], env=writer_env).stdout)
    assert exp["updating"] == ["AIO-API-F-004283"]

    settled = json.loads(
        run_cli(
            ["--json", "settle", "run-144820", "--pr", "23110", "--merged", "--staged", str(staged_file)],
            env={**ws.env, "FACTS_ROLE": "server"},
        ).stdout
    )
    assert settled["outcome"] == "merged"
    assert {"code": "AIO-API-F-004283", "from": "updating", "to": "fresh"} in settled["facts"]
    assert {"claimId": "CLM-ai-obs-102", "from": "contradicted", "to": "fresh"} in settled["claims"]
    assert settled["codeReferencedHash"] == "332cb4ac"


def test_pr_145673_deleted_large_ai_properties_retires_with_replaced_by(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    (ws.source_dir / "nodejs/src/ingestion/pipelines/ai/large-ai-properties.ts").unlink()
    patch_path = tmp_path / "145673.patch"
    patch_path.write_text(
        "diff --git a/nodejs/src/ingestion/pipelines/ai/large-ai-properties.ts b/nodejs/src/ingestion/pipelines/ai/large-ai-properties.ts\n"
        "deleted file mode 100644\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = json.loads(
        run_cli(
            ["--json", "check", "--repo", "posthog", "--commit", "b13f7852", "--diff", str(patch_path)], env=judge_env
        ).stdout
    )
    assert [f["code"] for f in chk["facts"]["gone"]] == ["AIO-API-F-000193"]

    writer_env = {**ws.env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-145673"}
    minted = json.loads(
        run_cli(
            [
                "--json",
                "propose",
                "--surface",
                "api",
                "--summary",
                "Shares heavy_properties across ingestion and backend via AIEventLimits.",
                "--pin",
                "posthog:products/ai_observability/backend/ai_event_limits.py#AIEventLimits",
                "--quote",
                "heavy_properties: tuple[str, ...]",
            ],
            env=writer_env,
        ).stdout
    )
    assert minted["code"] == "AIO-API-F-004290"

    ret = json.loads(
        run_cli(
            [
                "--json",
                "retire",
                "AIO-API-F-000193",
                "--replaced-by",
                "AIO-API-F-004290",
                "--reason",
                "Shared heavy_properties moved into AIEventLimits.",
            ],
            env=writer_env,
        ).stdout
    )
    assert ret["prevState"] == "gone"
    assert ret["state"] == "retired"
    assert ret["replacedBy"] == "AIO-API-F-004290"


def test_pr_140435_deleted_taggers_surfaces_retire_and_unbind_claims(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    (ws.source_dir / "products/ai_observability/backend/api/taggers.py").unlink()
    (ws.source_dir / "products/ai_observability/frontend/tags/TaggerScene.tsx").unlink()
    (ws.source_dir / "products/ai_observability/mcp/tools.yaml").write_text("", encoding="utf-8")

    patch_path = tmp_path / "140435.patch"
    patch_path.write_text(
        "diff --git a/products/ai_observability/backend/api/taggers.py b/products/ai_observability/backend/api/taggers.py\n"
        "deleted file mode 100644\n"
        "diff --git a/products/ai_observability/frontend/tags/TaggerScene.tsx b/products/ai_observability/frontend/tags/TaggerScene.tsx\n"
        "deleted file mode 100644\n"
        "diff --git a/products/ai_observability/mcp/tools.yaml b/products/ai_observability/mcp/tools.yaml\n"
        "-taggers-list:\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = json.loads(
        run_cli(
            ["--json", "check", "--repo", "posthog", "--commit", "1dcbf7a5", "--diff", str(patch_path)], env=judge_env
        ).stdout
    )
    gone_codes = {f["code"] for f in chk["facts"]["gone"]}
    assert gone_codes == {"AIO-API-F-003100", "AIO-UI-F-000501", "AIO-MCP-F-000012"}
    assert chk["claims"]["stale"] == ["CLM-ai-obs-103"]

    writer_env = {**ws.env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-140435"}
    for code in ("AIO-API-F-003100", "AIO-UI-F-000501", "AIO-MCP-F-000012"):
        ret = json.loads(
            run_cli(
                ["--json", "retire", code, "--reason", "Taggers removed across UI, API, and MCP."], env=writer_env
            ).stdout
        )
        assert ret["state"] == "retired"
        if code == "AIO-MCP-F-000012":
            assert ret["unboundClaims"] == ["CLM-ai-obs-103"]


def test_pr_144276_net_new_distributed_trace_link_propose_bind_and_closed_code_burn(tmp_path: Path) -> None:
    ws = _seed_aio_replay_workspace(tmp_path)
    dist_py = ws.source_dir / "products/ai_observability/backend/logic/traces/distributed_trace.py"
    dist_py.parent.mkdir(parents=True, exist_ok=True)
    dist_py.write_text(
        "def resolve_distributed_trace_link(span_id: str) -> str | None:\n"
        '    return f"/traces/distributed/{span_id}"\n',
        encoding="utf-8",
    )
    patch_path = tmp_path / "144276.patch"
    patch_path.write_text(
        "diff --git a/products/ai_observability/backend/logic/traces/distributed_trace.py "
        "b/products/ai_observability/backend/logic/traces/distributed_trace.py\n"
        "new file mode 100644\n"
        "+def resolve_distributed_trace_link(span_id: str) -> str | None:\n",
        encoding="utf-8",
    )

    judge_env = {**ws.env, "FACTS_ROLE": "judge"}
    chk = json.loads(
        run_cli(
            ["--json", "check", "--repo", "posthog", "--commit", "49df2b61", "--diff", str(patch_path)], env=judge_env
        ).stdout
    )
    assert "products/ai_observability/backend/logic/traces/distributed_trace.py" in chk["unmappedFiles"]

    writer_env = {**ws.env, "FACTS_ROLE": "writer", "FACTS_RUN_ID": "run-144276"}
    prop = json.loads(
        run_cli(
            [
                "--json",
                "propose",
                "--surface",
                "api",
                "--summary",
                "Resolves an AI trace step span ID to its distributed trace view.",
                "--pin",
                "posthog:products/ai_observability/backend/logic/traces/distributed_trace.py#resolve_distributed_trace_link",
                "--quote",
                "def resolve_distributed_trace_link(span_id: str) -> str | None:",
            ],
            env=writer_env,
        ).stdout
    )
    assert prop["code"] == "AIO-API-F-004290"

    traces_mdx = ws.docs_dir / "contents/docs/ai-observability/traces.mdx"
    traces_mdx.write_text(
        traces_mdx.read_text(encoding="utf-8")
        + "\nOpen the linked OpenTelemetry distributed trace from any AI span.\n",
        encoding="utf-8",
    )
    bound = json.loads(
        run_cli(
            [
                "--json",
                "bind",
                "contents/docs/ai-observability/traces.mdx",
                "--line",
                "7",
                "--codes",
                "AIO-API-F-004290",
            ],
            env=writer_env,
        ).stdout
    )
    claim_id = bound["claimId"]

    staged_file = tmp_path / "context-mill" / ".git" / "facts-change.json"
    run_cli(["--json", "export", "--out", str(staged_file)], env=writer_env)

    closed_copy = tmp_path / "closed-144276"
    shutil.copytree(tmp_path / "context-mill", closed_copy / "context-mill")
    shutil.copytree(ws.docs_dir, closed_copy / "posthog.com")
    shutil.copytree(ws.source_dir, closed_copy / "posthog")

    # Merged path promotes both fact and bound claim to `fresh`.
    merged = json.loads(
        run_cli(
            ["--json", "settle", "run-144276", "--pr", "23999", "--merged", "--staged", str(staged_file)],
            env={**ws.env, "FACTS_ROLE": "server"},
        ).stdout
    )
    assert {"code": "AIO-API-F-004290", "from": "proposed", "to": "fresh"} in merged["facts"]
    assert {"claimId": claim_id, "from": "unbound", "to": "fresh"} in merged["claims"]
    assert merged["codeReferencedHash"] == "49df2b61"

    # Closed path burns `AIO-API-F-004290` permanently so next run mints `AIO-API-F-004291`.
    closed_env = {
        "FACTS_PRODUCT": "ai-observability",
        "FACTS_REPO_DIR": str(closed_copy / "context-mill"),
        "DOCS_REPO_DIR": str(closed_copy / "posthog.com"),
        "SOURCE_REPO_DIR": str(closed_copy / "posthog"),
    }
    closed_res = json.loads(
        run_cli(
            [
                "--json",
                "settle",
                "run-144276",
                "--pr",
                "23999",
                "--closed",
                "--staged",
                str(closed_copy / "context-mill" / ".git" / "facts-change.json"),
            ],
            env={**closed_env, "FACTS_ROLE": "server"},
        ).stdout
    )
    assert {"code": "AIO-API-F-004290", "from": "proposed", "to": "retired"} in closed_res["facts"]

    reminted = json.loads(
        run_cli(
            [
                "--json",
                "propose",
                "--run",
                "run-retry-144276",
                "--surface",
                "api",
                "--summary",
                "Retry distributed trace link fact after PR close.",
                "--pin",
                "posthog:products/ai_observability/backend/logic/traces/distributed_trace.py#resolve_distributed_trace_link",
                "--quote",
                "def resolve_distributed_trace_link(span_id: str) -> str | None:",
            ],
            env={**closed_env, "FACTS_ROLE": "writer"},
        ).stdout
    )
    assert reminted["code"] == "AIO-API-F-004291"
