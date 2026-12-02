"""Shared register and repository fixture builders for `facts_cli` tests."""

from __future__ import annotations

import json
import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml


def md5_8(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class SampleFactsEnv:
    root: Path
    facts_dir: Path
    docs_dir: Path
    source_dir: Path
    env: dict[str, str]


def write_sample_aio_workspace(tmp_path: Path) -> SampleFactsEnv:
    facts_dir = tmp_path / "context-mill" / "facts"
    docs_dir = tmp_path / "posthog.com"
    source_dir = tmp_path / "posthog"

    (facts_dir / "products").mkdir(parents=True, exist_ok=True)
    (facts_dir / "ai-observability" / "facts").mkdir(parents=True, exist_ok=True)
    (facts_dir / "seams" / "tracing").mkdir(parents=True, exist_ok=True)
    (facts_dir / "seams" / "surveys").mkdir(parents=True, exist_ok=True)
    (docs_dir / ".git").mkdir(parents=True, exist_ok=True)
    (tmp_path / "context-mill" / ".git").mkdir(parents=True, exist_ok=True)

    ai_rs = (
        "pub fn validate_ai_event(payload: &[u8]) -> bool {\n"
        '    let event_name = "$ai_generation";\n'
        "    !payload.is_empty() && !event_name.is_empty()\n"
        "}\n"
    )
    ai_limits_rs = "pub const AI_MAX_BYTES: usize = 5_000_000;\n"
    tagger_py = 'def list_legacy_taggers(team_id: int) -> list[str]:\n    return [f"tagger-{team_id}"]\n'
    trace_runner_py = (
        "class TraceQueryRunner:\n"
        "    def group_key(self) -> str:\n"
        '        return "ai_session_id = properties.$ai_session_id"\n'
    )

    files_to_write = {
        source_dir / "rust/capture/src/ai.rs": ai_rs,
        source_dir / "rust/capture/src/ai_limits.rs": ai_limits_rs,
        source_dir / "products/ai_observability/backend/taggers.py": tagger_py,
        source_dir / "posthog/hogql_queries/ai/trace_query_runner.py": trace_runner_py,
    }
    for path, content in files_to_write.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    obs_mdx = (
        "---\n"
        "title: AI observability\n"
        "---\n\n"
        "## Events and limits\n\n"
        "PostHog validates `$ai_generation` event properties before ingestion.\n\n"
        "AI events support payloads up to 5 MB by default.\n\n"
        "Configure legacy taggers from the Taggers endpoint.\n\n"
        "Groups AI generations under `$ai_trace_id` and optional `$ai_session_id`.\n"
    )
    obs_path = docs_dir / "contents/docs/ai-engineering/observability.mdx"
    obs_path.parent.mkdir(parents=True, exist_ok=True)
    obs_path.write_text(obs_mdx, encoding="utf-8")

    repos_yml = {
        "posthog": "base0001",
        "posthog.com": "docs0001",
        "codeReferencedHash": "base0001",
    }
    (facts_dir / "repos.yml").write_text(yaml.safe_dump(repos_yml, sort_keys=False), encoding="utf-8")

    product_yml = {
        "product": "ai-observability",
        "prefix": "AIO",
        "claim_prefix": "ai-obs",
        "docs_roots": ["contents/docs/ai-engineering", "contents/docs/ai-observability", "contents/docs/ai-evals"],
        "repo_prefixes": {
            "posthog": [
                "products/ai_observability/",
                "products/llm_analytics/",
                "rust/capture/src/ai",
                "posthog/hogql_queries/ai/",
                "nodejs/src/ingestion/pipelines/ai/",
            ],
        },
        "required_seams": ["tracing", "surveys"],
    }
    (facts_dir / "products" / "ai-observability.yml").write_text(
        yaml.safe_dump(product_yml, sort_keys=False), encoding="utf-8"
    )

    tool_yml = {
        "slug": "ai-observability",
        "prefix": "AIO",
        "use_cases": [{"code": "AIO-UC-01", "title": "Capture and inspect LLM traces"}],
        "chapters": ["ch-01-capture-llm-calls"],
    }
    (facts_dir / "ai-observability" / "tool.yml").write_text(
        yaml.safe_dump(tool_yml, sort_keys=False), encoding="utf-8"
    )

    codes_yml = {
        "prefix": "AIO",
        "codes": ["AIO-CH-01", "AIO-SC-01"],
        "leafCodes": ["AIO-API-F-0018", "AIO-API-F-0042", "AIO-API-F-0061", "AIO-PY-F-0009"],
        "retired": {},
        "retiredLeaves": {
            "AIO-API-F-0108": {
                "surface": "api",
                "kind": "behavior",
                "summary": "Retired historical API helper.",
                "reason": "Removed before baseline.",
                "retiredAt": "2026-10-01",
            }
        },
    }
    (facts_dir / "ai-observability" / "codes.yml").write_text(
        yaml.safe_dump(codes_yml, sort_keys=False), encoding="utf-8"
    )

    api_facts = [
        {
            "code": "AIO-API-F-0018",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Validates $ai_generation event properties on ingestion.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "rust/capture/src/ai.rs",
                    "symbol": "validate_ai_event",
                    "commit": "base0001",
                    "md5": md5_8(ai_rs),
                    "quote": 'let event_name = "$ai_generation";',
                    "startLine": 1,
                    "endLine": 4,
                }
            ],
        },
        {
            "code": "AIO-API-F-0042",
            "state": "fresh",
            "surface": "api",
            "kind": "limit",
            "summary": "Caps default AI capture payload size at 5 MB.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "rust/capture/src/ai_limits.rs",
                    "symbol": "AI_MAX_BYTES",
                    "commit": "base0001",
                    "md5": md5_8(ai_limits_rs),
                    "quote": "pub const AI_MAX_BYTES: usize = 5_000_000;",
                    "startLine": 1,
                    "endLine": 1,
                }
            ],
        },
        {
            "code": "AIO-API-F-0061",
            "state": "fresh",
            "surface": "api",
            "kind": "behavior",
            "summary": "Groups AI generations under $ai_trace_id and optional $ai_session_id.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "posthog/hogql_queries/ai/trace_query_runner.py",
                    "symbol": "TraceQueryRunner",
                    "commit": "base0001",
                    "md5": md5_8(trace_runner_py),
                    "quote": "ai_session_id = properties.$ai_session_id",
                    "startLine": 1,
                    "endLine": 3,
                }
            ],
        },
    ]
    (facts_dir / "ai-observability" / "facts" / "api.jsonl").write_text(
        "\n".join(json.dumps(row) for row in api_facts) + "\n", encoding="utf-8"
    )

    py_facts = [
        {
            "code": "AIO-PY-F-0009",
            "state": "fresh",
            "surface": "py",
            "kind": "endpoint",
            "summary": "Lists legacy prompt taggers for a team.",
            "flag": None,
            "pins": [
                {
                    "repo": "posthog",
                    "path": "products/ai_observability/backend/taggers.py",
                    "symbol": "list_legacy_taggers",
                    "commit": "base0001",
                    "md5": md5_8(tagger_py),
                    "quote": "def list_legacy_taggers(team_id: int) -> list[str]:",
                    "startLine": 1,
                    "endLine": 2,
                }
            ],
        }
    ]
    (facts_dir / "ai-observability" / "facts" / "py.jsonl").write_text(
        "\n".join(json.dumps(row) for row in py_facts) + "\n", encoding="utf-8"
    )

    docsmap = {
        "product": "ai-observability",
        "pages": {
            "contents/docs/ai-engineering/observability.mdx": {
                "pieces": [
                    {
                        "claimId": "CLM-ai-obs-014",
                        "line": 7,
                        "endLine": 7,
                        "state": "fresh",
                        "text": "PostHog validates `$ai_generation` event properties before ingestion.",
                        "headingPath": "Events and limits",
                        "facts": ["AIO-API-F-0018"],
                        "crossFacts": [],
                    },
                    {
                        "claimId": "CLM-ai-obs-003",
                        "line": 9,
                        "endLine": 9,
                        "state": "fresh",
                        "text": "AI events support payloads up to 5 MB by default.",
                        "headingPath": "Events and limits",
                        "facts": ["AIO-API-F-0042"],
                        "crossFacts": ["TRC-API-F-0019"],
                    },
                    {
                        "claimId": "CLM-ai-obs-022",
                        "line": 11,
                        "endLine": 11,
                        "state": "fresh",
                        "text": "Configure legacy taggers from the Taggers endpoint.",
                        "headingPath": "Events and limits",
                        "facts": ["AIO-PY-F-0009"],
                        "crossFacts": ["SRV-UI-F-0004"],
                    },
                    {
                        "claimId": "CLM-ai-obs-031",
                        "line": 13,
                        "endLine": 13,
                        "state": "fresh",
                        "text": "Groups AI generations under `$ai_trace_id` and optional `$ai_session_id`.",
                        "headingPath": "Events and limits",
                        "facts": ["AIO-API-F-0061"],
                        "crossFacts": [],
                    },
                ]
            }
        },
    }
    (facts_dir / "ai-observability" / "docsmap.json").write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")

    reach_json = {
        "product": "ai-observability",
        "symbols": {
            "posthog:rust/capture/src/ai_limits.rs#AI_MAX_BYTES": ["AIO-API-F-0042"],
        },
    }
    (facts_dir / "ai-observability" / "reach.json").write_text(
        json.dumps(reach_json, indent=2) + "\n", encoding="utf-8"
    )

    tracing_seam = [
        {
            "product": "tracing",
            "code": "TRC-API-F-0019",
            "surface": "api",
            "summary": "Forwards AI span attributes to OTel ingestion.",
            "repo": "posthog",
            "path": "rust/capture/src/otel.rs",
            "symbol": "forward_ai_spans",
        }
    ]
    surveys_seam = [
        {
            "product": "surveys",
            "code": "SRV-UI-F-0004",
            "surface": "ui",
            "summary": "Links AI generation feedback to an in-app survey prompt.",
            "repo": "posthog",
            "path": "products/surveys/frontend/SurveyPrompt.tsx",
            "symbol": "SurveyPrompt",
        }
    ]
    (facts_dir / "seams" / "tracing" / "facts.json").write_text(
        json.dumps(tracing_seam, indent=2) + "\n", encoding="utf-8"
    )
    (facts_dir / "seams" / "surveys" / "facts.json").write_text(
        json.dumps(surveys_seam, indent=2) + "\n", encoding="utf-8"
    )

    env = {
        "FACTS_PRODUCT": "ai-observability",
        "FACTS_REPO_DIR": str(tmp_path / "context-mill"),
        "DOCS_REPO_DIR": str(docs_dir),
        "SOURCE_REPO_DIR": str(source_dir),
    }
    return SampleFactsEnv(
        root=tmp_path,
        facts_dir=facts_dir,
        docs_dir=docs_dir,
        source_dir=source_dir,
        env=env,
    )
