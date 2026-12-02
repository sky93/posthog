"""Standalone zipapp bundle tests (`python3 -I -S` from empty `/tmp` with zero repo imports)."""

from __future__ import annotations

import os
import sys
import json
import stat
import zipfile
import subprocess
from pathlib import Path

import yaml

from products.knowledge_writer.facts_cli import build_facts_cli

from .conftest import write_sample_aio_workspace

FACTS_CLI_SOURCE_DIR = Path(build_facts_cli.__file__).resolve().parent
INSTALLED_YAML_DIR = Path(yaml.__file__).resolve().parent


def test_build_bundle_produces_executable_isolated_zipapp_with_zero_repo_imports(tmp_path: Path) -> None:
    bundle_path = tmp_path / "isolated-bin" / "facts"
    build_facts_cli.build_bundle(
        source_dir=FACTS_CLI_SOURCE_DIR,
        yaml_source=INSTALLED_YAML_DIR,
        output=bundle_path,
    )

    assert bundle_path.is_file()
    raw = bundle_path.read_bytes()
    assert raw.startswith(b"#!/usr/bin/env -S /usr/bin/python3 -I -S\n")
    assert bundle_path.stat().st_mode & stat.S_IXUSR

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
    assert "__main__.py" in names
    assert "facts_cli/cli.py" in names
    assert "facts_cli/commands.py" in names
    assert "facts_cli/models.py" in names
    assert "facts_cli/tools.py" in names
    assert "facts_cli/types.py" in names
    assert "yaml/__init__.py" in names
    assert not any(name.startswith(("posthog/", "django/", "pydantic/")) for name in names)


def test_standalone_zipapp_runs_under_python_isolated_no_site_from_empty_tmp(tmp_path: Path) -> None:
    ws = write_sample_aio_workspace(tmp_path / "workspace")
    empty_cwd = tmp_path / "empty-cwd"
    empty_cwd.mkdir()

    bundle_path = tmp_path / "bin" / "facts"
    build_facts_cli.build_bundle(
        source_dir=FACTS_CLI_SOURCE_DIR,
        yaml_source=INSTALLED_YAML_DIR,
        output=bundle_path,
    )

    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(empty_cwd),
        **ws.env,
    }

    # 1) Direct execution via `/usr/bin/env -S /usr/bin/python3 -I -S` shebang AND `sys.executable -I -S`
    for cmd_prefix in ([str(bundle_path)], [sys.executable, "-I", "-S", str(bundle_path)]):
        help_proc = subprocess.run(
            [*cmd_prefix, "--help"],
            cwd=empty_cwd,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert help_proc.returncode == 0, help_proc.stderr
        assert "propose" in help_proc.stdout
        assert "settle" in help_proc.stdout

        query_proc = subprocess.run(
            [*cmd_prefix, "--product", "ai-observability", "--json", "query", "TraceQueryRunner"],
            cwd=empty_cwd,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert query_proc.returncode == 0, query_proc.stderr
        assert query_proc.stderr == ""
        parsed = json.loads(query_proc.stdout)
        assert parsed["matches"][0]["code"] == "AIO-API-F-0061"

    # 2) Role enforcement inside standalone zipapp (`FACTS_ROLE=writer` blocks `judge` with exit 1)
    blocked_proc = subprocess.run(
        [str(bundle_path), "--json", "judge", "CLM-ai-obs-014", "--clear", "--reason", "blocked"],
        cwd=empty_cwd,
        env={**clean_env, "FACTS_ROLE": "writer"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked_proc.returncode == 1
    assert blocked_proc.stderr != ""
