"""Symbol slicing, MDX splitting, human drift reconciliation, FTS5 search, and impact tools."""

from __future__ import annotations

import re
import ast
import hashlib
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import FactsRegister
from .types import (
    Claim,
    ClaimState,
    Fact,
    FactState,
    ImpactClaimHit,
    ImpactOutput,
    ImpactPage,
    ImpactSeamHit,
    Pin,
    PinDeltaKind,
    SeamFact,
)

MAX_CODE_PLAIN_TEXT_CHARS = 1200

DEFAULT_EXCLUDED_PATH_RE = re.compile(
    r"(?:^|/)(?:migrations|__tests__|__mocks__|__snapshots__|tests?|fixtures)(?:/|$)"
    r"|(?:^|/)(?:conftest|factories)\.py$"
    r"|(?:^|/)test_[^/]+\.py$"
    r"|_test\.(?:py|go|rs|dart)$"
    r"|_tests\.rs$"
    r"|\.(?:test|spec|stories)\.[A-Za-z0-9]+$"
    r"|Tests?\.(?:swift|kt)$"
    r"|backend/(?:admin|apps|management/commands)(?:/|\.py$)"
    r"|_sql\.py$"
    r"|(?:^|/)(?:service_jwt\.py|scoped-service-jwt\.ts|async-function-registry\.ts)$"
)

INTERNAL_EXECUTION_PATH_RE = re.compile(
    r"(?:^|/)(?:services|consumers|temporal|facade|async-functions|tasks|internal)(?:/|$)"
)
PUBLIC_ENTRYPOINT_PATH_RE = re.compile(r"(?:^|/)(?:presentation/views|frontend|mcp/tools\.ya?ml)(?:/|$)")

BRACE_DECL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("const", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+|export\s+)?(?:const|static|let)\s+([A-Za-z_][A-Za-z0-9_]*)")),
    (
        "function",
        re.compile(
            r"^\s*(?:pub(?:\([^)]*\))?\s+|export\s+)?(?:async\s+)?(?:fn|function|func)\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    (
        "class",
        re.compile(
            r"^\s*(?:pub(?:\([^)]*\))?\s+|export\s+)?(?:class|struct|enum|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
)

YAML_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)\s*:(?:\s.*)?$")

CONTAINER_JSX_RE = re.compile(
    r"^(?:Steps|Step|MultiLanguage|QuestLog|QuestLogItem|Tab(?:\..+)?|OnboardingContentWrapper|OSButtonGroup)$",
    re.IGNORECASE,
)
MEDIA_LINE_RE = re.compile(
    r"^(?:!\[[^\]]*\]\([^)]+\)|<(?:ProductScreenshot|ProductVideo|img|video)\b)",
    re.IGNORECASE,
)

STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "your",
        "are",
        "can",
        "use",
        "see",
    }
)


@dataclass(frozen=True)
class SymbolSlice:
    repo: str
    path: str
    symbol: str
    kind: str
    start_line: int
    end_line: int
    text: str
    md5: str
    internal_execution: bool = False


@dataclass(frozen=True)
class PinClassification:
    kind: PinDeltaKind
    pin: Pin
    updated_pin: Pin | None = None
    relocated_from: str | None = None


@dataclass(frozen=True)
class FeatureFlagDelta:
    added_flags: tuple[str, ...]
    removed_flags: tuple[str, ...]
    is_deferred_unreleased: bool


@dataclass(frozen=True)
class MdxPiece:
    piece_id: str
    page: str
    kind: str
    heading_path: str
    start_line: int
    end_line: int
    text: str
    plain_text: str
    mappable: bool
    pre_state: ClaimState | None = None


@dataclass(frozen=True)
class HumanDriftReconciliation:
    reconciled_claims: tuple[Claim, ...]
    retired_claim_ids: tuple[str, ...]
    unmapped_pieces: tuple[MdxPiece, ...]
    exact_same_page: int
    moved_cross_page: int
    human_edited: int


def compute_slice_md5(slice_text: str) -> str:
    normalized = slice_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()[:8]


def is_excluded_source_path(
    repo: str,
    path: str,
    excluded_patterns: tuple[str, ...] = (),
) -> bool:
    _ = repo
    norm = path.strip("/")
    if DEFAULT_EXCLUDED_PATH_RE.search(norm):
        return True
    return any(re.search(pattern, norm) is not None for pattern in excluded_patterns)


def is_internal_execution_path(repo: str, path: str) -> bool:
    if is_excluded_source_path(repo, path):
        return False
    norm = path.strip("/")
    if PUBLIC_ENTRYPOINT_PATH_RE.search(norm):
        return False
    return INTERNAL_EXECUTION_PATH_RE.search(norm) is not None


def _python_node_start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", ())
    if decorators:
        return min(int(getattr(d, "lineno", 1)) for d in decorators)
    return int(getattr(node, "lineno", 1))


def _slice_from_lines(
    repo: str,
    path: str,
    symbol: str,
    kind: str,
    lines: list[str],
    start_line: int,
    end_line: int,
    internal_exec: bool,
) -> SymbolSlice:
    snippet = "\n".join(lines[start_line - 1 : end_line]).strip()
    return SymbolSlice(
        repo=repo,
        path=path,
        symbol=symbol,
        kind=kind,
        start_line=start_line,
        end_line=end_line,
        text=snippet,
        md5=compute_slice_md5(snippet),
        internal_execution=internal_exec,
    )


def _index_python_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    internal_exec = is_internal_execution_path(repo, path)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _index_brace_or_line_symbols(repo, path, text)

    results: list[SymbolSlice] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = int(getattr(node, "end_lineno", node.lineno))
            results.append(
                _slice_from_lines(
                    repo, path, node.name, "function", lines, _python_node_start(node), end, internal_exec
                )
            )
        elif isinstance(node, ast.ClassDef):
            end = int(getattr(node, "end_lineno", node.lineno))
            results.append(
                _slice_from_lines(repo, path, node.name, "class", lines, _python_node_start(node), end, internal_exec)
            )
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    c_end = int(getattr(child, "end_lineno", child.lineno))
                    qual = f"{node.name}.{child.name}"
                    results.append(
                        _slice_from_lines(
                            repo, path, qual, "method", lines, _python_node_start(child), c_end, internal_exec
                        )
                    )
        elif isinstance(node, ast.Assign):
            end = int(getattr(node, "end_lineno", node.lineno))
            for target in node.targets:
                if isinstance(target, ast.Name):
                    results.append(
                        _slice_from_lines(repo, path, target.id, "const", lines, node.lineno, end, internal_exec)
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            end = int(getattr(node, "end_lineno", node.lineno))
            results.append(
                _slice_from_lines(repo, path, node.target.id, "const", lines, node.lineno, end, internal_exec)
            )
    return tuple(results)


def _scan_statement_end(lines: list[str], start_idx: int) -> int:
    brace_depth = 0
    bracket_depth = 0
    saw_open = False
    for idx in range(start_idx, len(lines)):
        cleaned = re.sub(r"//.*$", "", lines[idx])
        cleaned = re.sub(r"'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"", '""', cleaned)
        for ch in cleaned:
            if ch == "{":
                brace_depth += 1
                saw_open = True
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == "[":
                bracket_depth += 1
                saw_open = True
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
        if saw_open and brace_depth == 0 and bracket_depth == 0:
            return idx + 1
        if not saw_open and cleaned.rstrip().endswith(";"):
            return idx + 1
    return start_idx + 1


def _index_brace_or_line_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    internal_exec = is_internal_execution_path(repo, path)
    results: list[SymbolSlice] = []
    for idx, line in enumerate(lines):
        for kind, pattern in BRACE_DECL_PATTERNS:
            match = pattern.match(line)
            if match is not None:
                sym = match.group(1)
                end_line = _scan_statement_end(lines, idx)
                results.append(_slice_from_lines(repo, path, sym, kind, lines, idx + 1, end_line, internal_exec))
                break
    return tuple(results)


def _index_yaml_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    internal_exec = is_internal_execution_path(repo, path)
    results: list[SymbolSlice] = []
    for idx, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = YAML_KEY_RE.match(line)
        if match is None:
            continue
        indent = len(match.group(1))
        if indent > 2:
            continue
        key = match.group(2)
        end_idx = idx
        for nxt in range(idx + 1, len(lines)):
            nxt_line = lines[nxt]
            if not nxt_line.strip():
                continue
            nxt_indent = len(nxt_line) - len(nxt_line.lstrip(" "))
            if nxt_indent <= indent and not nxt_line.lstrip().startswith("-"):
                break
            end_idx = nxt
        results.append(_slice_from_lines(repo, path, key, "config", lines, idx + 1, end_idx + 1, internal_exec))
    return tuple(results)


def index_source_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    norm = path.lower()
    if norm.endswith(".py"):
        return _index_python_symbols(repo, path, text)
    if norm.endswith((".yml", ".yaml")):
        return _index_yaml_symbols(repo, path, text)
    return _index_brace_or_line_symbols(repo, path, text)


def slice_symbol(repo: str, path: str, text: str, symbol: str) -> SymbolSlice | None:
    if symbol == "*":
        norm = text.replace("\r\n", "\n").replace("\r", "\n")
        line_count = max(1, len(norm.splitlines()))
        return SymbolSlice(
            repo=repo,
            path=path,
            symbol="*",
            kind="file",
            start_line=1,
            end_line=line_count,
            text=norm.strip(),
            md5=compute_slice_md5(norm),
            internal_execution=is_internal_execution_path(repo, path),
        )
    for item in index_source_symbols(repo, path, text):
        if item.symbol == symbol:
            return item
    return None


def classify_pin(
    pin: Pin,
    *,
    head_commit: str,
    file_text: str | None,
    repo_files: Mapping[str, str] | None = None,
) -> PinClassification:
    if file_text is not None:
        sliced = slice_symbol(pin.repo, pin.path, file_text, pin.symbol)
        if sliced is not None:
            updated = Pin(
                repo=pin.repo,
                path=pin.path,
                symbol=pin.symbol,
                commit=head_commit,
                md5=sliced.md5,
                quote=pin.quote,
                start_line=sliced.start_line,
                end_line=sliced.end_line,
            )
            if sliced.md5 == pin.md5:
                return PinClassification(kind=PinDeltaKind.SAME, pin=pin, updated_pin=updated)
            if pin.quote in sliced.text:
                return PinClassification(kind=PinDeltaKind.RECHECK, pin=pin, updated_pin=updated)
            return PinClassification(kind=PinDeltaKind.STALE, pin=pin, updated_pin=updated)

    if repo_files:
        for cand_path, cand_text in sorted(repo_files.items()):
            if cand_path == pin.path or is_excluded_source_path(pin.repo, cand_path):
                continue
            cand_slice = slice_symbol(pin.repo, cand_path, cand_text, pin.symbol)
            if cand_slice is not None and (cand_slice.md5 == pin.md5 or pin.quote in cand_slice.text):
                relocated_pin = Pin(
                    repo=pin.repo,
                    path=cand_path,
                    symbol=pin.symbol,
                    commit=head_commit,
                    md5=cand_slice.md5,
                    quote=pin.quote,
                    start_line=cand_slice.start_line,
                    end_line=cand_slice.end_line,
                )
                return PinClassification(
                    kind=PinDeltaKind.RELOCATED,
                    pin=pin,
                    updated_pin=relocated_pin,
                    relocated_from=pin.path,
                )

    return PinClassification(kind=PinDeltaKind.GONE, pin=pin)


def _extract_diff_flags(diff_text: str, prefix_char: str) -> set[str]:
    found: set[str] = set()
    triple = prefix_char * 3
    for line in diff_text.splitlines():
        if not line.startswith(prefix_char) or line.startswith(triple):
            continue
        for match in re.finditer(r"FEATURE_FLAGS\.([A-Z0-9_]+)", line):
            found.add(match.group(1))
        for match in re.finditer(r"useFeatureFlag\(\s*['\"]([A-Za-z0-9_-]+)['\"]", line):
            found.add(match.group(1).upper().replace("-", "_"))
        for match in re.finditer(r"feature_flag\s*[:=]\s*['\"]([A-Za-z0-9_-]+)['\"]", line):
            found.add(match.group(1).upper().replace("-", "_"))
    return found


def inspect_feature_flag_gate(title: str, diff_text: str) -> FeatureFlagDelta:
    added_raw = _extract_diff_flags(diff_text, "+")
    removed_raw = _extract_diff_flags(diff_text, "-")
    added = tuple(sorted(added_raw - removed_raw))
    removed = tuple(sorted(removed_raw - added_raw))

    title_flagged = re.search(r"\bbehind a (?:feature |nav )?flag\b|\btrial\b", title, re.IGNORECASE) is not None
    title_unflag = (
        re.search(
            r"\b(?:remove|drop|delete|clean up)\b.*\bflag\b|\bship\b.*\b(?:only|everyone)\b",
            title,
            re.IGNORECASE,
        )
        is not None
    )
    has_flag_token = re.search(r"FEATURE_FLAGS|useFeatureFlag|feature_flag", diff_text) is not None
    deferred = len(removed) == 0 and not title_unflag and (len(added) > 0 or (title_flagged and has_flag_token))
    return FeatureFlagDelta(
        added_flags=added,
        removed_flags=removed,
        is_deferred_unreleased=deferred,
    )


def strip_mdx_markup(text: str) -> str:
    cleaned = re.sub(r"<!--[\s\S]*?-->", " ", text)
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)|<img\b[^>]*>", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"</?[A-Za-z][^>]*>", " ", cleaned)
    cleaned = re.sub(r"^\s{0,3}#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*>\s?", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[`*~|]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _make_mdx_piece(
    page: str,
    kind: str,
    start_line: int,
    end_line: int,
    raw_chunk: str,
    heading_stack: list[tuple[int, str]],
    *,
    force_structural: bool = False,
) -> MdxPiece | None:
    trimmed = raw_chunk.strip()
    if not trimmed:
        return None
    plain = trimmed[:MAX_CODE_PLAIN_TEXT_CHARS] if kind == "code" else strip_mdx_markup(trimmed)
    heading_path = " > ".join(title for _, title in heading_stack)
    is_media = MEDIA_LINE_RE.match(trimmed) is not None
    is_struct = force_structural or kind in ("frontmatter", "import", "heading") or (not plain and not is_media)
    if is_struct:
        pre_state: ClaimState | None = ClaimState.STRUCTURAL
    elif is_media:
        pre_state = ClaimState.UNVERIFIED
    elif len(plain) < 16:
        pre_state = ClaimState.STRUCTURAL
    else:
        pre_state = None
    mappable = not is_struct and not is_media and len(plain) >= 16
    return MdxPiece(
        piece_id=f"{page}#L{start_line}-L{end_line}",
        page=page,
        kind=kind,
        heading_path=heading_path,
        start_line=start_line,
        end_line=end_line,
        text=trimmed,
        plain_text=plain,
        mappable=mappable,
        pre_state=pre_state,
    )


def _scan_jsx_piece(lines: list[str], idx: int) -> tuple[int, bool]:
    trimmed = lines[idx].strip()
    tag_match = re.match(r"^<([A-Za-z0-9_.]+)", trimmed)
    tag = tag_match.group(1) if tag_match else ""
    open_end = idx
    while (
        open_end + 1 < len(lines)
        and not lines[open_end].strip().endswith(">")
        and not re.match(r"^(`{3,}|~{3,})", lines[open_end + 1].strip())
        and lines[open_end + 1].strip() != ""
        and open_end - idx < 20
    ):
        open_end += 1

    open_block = "\n".join(lines[idx : open_end + 1])
    if lines[open_end].strip().endswith("/>"):
        return open_end, not MEDIA_LINE_RE.match(trimmed)
    if tag and f"</{tag}>" in open_block:
        return open_end, False
    if tag and CONTAINER_JSX_RE.match(tag):
        return open_end, True

    if tag:
        for k in range(open_end + 1, min(len(lines), idx + 13)):
            kt = lines[k].strip()
            if re.match(r"^(`{3,}|~{3,})", kt) or re.match(r"^#{1,6}\s", kt) or re.match(r"^<[A-Z]", kt):
                break
            if f"</{tag}>" in kt:
                return k, False
    return open_end, True


def split_mdx(page: str, raw_text: str) -> tuple[MdxPiece, ...]:
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pieces: list[MdxPiece] = []
    heading_stack: list[tuple[int, str]] = []
    idx = 0

    def emit(kind: str, s_line: int, e_line: int, chunk: str, *, structural: bool = False) -> None:
        piece = _make_mdx_piece(page, kind, s_line, e_line, chunk, heading_stack, force_structural=structural)
        if piece is not None:
            pieces.append(piece)

    if lines and lines[0].strip() == "---":
        end = 1
        while end < len(lines) and lines[end].strip() != "---":
            end += 1
        capped = min(end + 1, len(lines))
        emit("frontmatter", 1, capped, "\n".join(lines[:capped]), structural=True)
        idx = end + 1

    while idx < len(lines):
        trimmed = lines[idx].strip()
        if not trimmed:
            idx += 1
            continue

        if re.match(r"^(?:import|export)\s", trimmed):
            end = idx
            while end + 1 < len(lines) and not re.search(r"[;{}]$", lines[end].strip()) and lines[end + 1].strip():
                end += 1
            emit("import", idx + 1, end + 1, "\n".join(lines[idx : end + 1]), structural=True)
            idx = end + 1
            continue

        hm = re.match(r"^(#{1,6})\s+(.+)$", trimmed)
        if hm is not None:
            lvl = len(hm.group(1))
            heading_stack = [item for item in heading_stack if item[0] < lvl]
            heading_stack.append((lvl, strip_mdx_markup(hm.group(2))))
            emit("heading", idx + 1, idx + 1, trimmed, structural=True)
            idx += 1
            continue

        fence = re.match(r"^(`{3,}|~{3,})", trimmed)
        if fence is not None:
            f_char = fence.group(1)[0]
            f_len = len(fence.group(1))
            close_re = re.compile(rf"^{re.escape(f_char)}{{{f_len},}}\s*$")
            end = idx + 1
            while end < len(lines) and not close_re.match(lines[end].strip()):
                end += 1
            capped = min(end + 1, len(lines))
            emit("code", idx + 1, capped, "\n".join(lines[idx:capped]))
            idx = end + 1
            continue

        if trimmed.startswith("|") and idx + 1 < len(lines) and re.match(r"^\s*\|[\s:-]+\|", lines[idx + 1]):
            emit("heading", idx + 1, idx + 2, f"{trimmed}\n{lines[idx + 1].strip()}", structural=True)
            idx += 2
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                emit("table_row", idx + 1, idx + 1, lines[idx].strip())
                idx += 1
            continue

        if re.match(r"^(?:[-*+]|\d+[.)])\s+", trimmed):
            end = idx
            while (
                end + 1 < len(lines)
                and lines[end + 1].strip() != ""
                and not re.match(r"^(?:[-*+]|\d+[.)]|#{1,6}|```|~~~|\||</?[A-Z])\s*", lines[end + 1].strip())
                and re.match(r"^\s{2,}", lines[end + 1])
            ):
                end += 1
            emit("list_item", idx + 1, end + 1, "\n".join(lines[idx : end + 1]))
            idx = end + 1
            continue

        if re.match(r"^</[A-Za-z][A-Za-z0-9_.]*\s*>$", trimmed):
            emit("jsx", idx + 1, idx + 1, trimmed, structural=True)
            idx += 1
            continue

        if re.match(r"^<[A-Z]", trimmed):
            end_idx, is_struct = _scan_jsx_piece(lines, idx)
            emit("jsx", idx + 1, end_idx + 1, "\n".join(lines[idx : end_idx + 1]), structural=is_struct)
            idx = end_idx + 1
            continue

        end = idx
        while (
            end + 1 < len(lines)
            and lines[end + 1].strip() != ""
            and not re.match(r"^(?:#{1,6}\s|```|~~~|(?:[-*+]|\d+[.)])\s|\||</?[A-Z]|import\s)", lines[end + 1].strip())
        ):
            end += 1
        emit("paragraph", idx + 1, end + 1, "\n".join(lines[idx : end + 1]))
        idx = end + 1

    return tuple(pieces)


def _norm_identity(text: str) -> str:
    return re.sub(r"\s+", " ", strip_mdx_markup(text)).strip().lower()


def _word_tokens(text: str) -> list[str]:
    cleaned = re.sub(r"[`*_#>\[\]()]", " ", text.lower())
    return re.findall(r"[a-z0-9$_.@-]{2,}", cleaned)


def _jaccard(set_a: set[str], set_b: set[str]) -> float:
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    return inter / float(len(set_a | set_b))


def _soft_drift_similarity(prev_raw: str, next_raw: str) -> float:
    words_a = _word_tokens(strip_mdx_markup(prev_raw))
    words_b = _word_tokens(strip_mdx_markup(next_raw))
    if not words_a or not words_b:
        return 0.0
    uni = _jaccard(set(words_a), set(words_b))
    bi_a = {f"{words_a[i]} {words_a[i + 1]}" for i in range(len(words_a) - 1)}
    bi_b = {f"{words_b[i]} {words_b[i + 1]}" for i in range(len(words_b) - 1)}
    bi = _jaccard(bi_a, bi_b) if bi_a and bi_b else uni
    ids_a = {m.group(1).lower() for m in re.finditer(r"`([^`\n]{2,60})`", prev_raw)}
    ids_b = {m.group(1).lower() for m in re.finditer(r"`([^`\n]{2,60})`", next_raw)}
    bonus = 0.2 * _jaccard(ids_a, ids_b) if ids_a and ids_b else 0.0
    return min(1.0, 0.6 * uni + 0.4 * bi + bonus)


def reconcile_human_mdx(
    prev_claims: Sequence[Claim],
    next_pieces: Sequence[MdxPiece],
    *,
    docs_commit: str | None = None,
) -> HumanDriftReconciliation:
    _ = docs_commit
    used_piece_ids: set[str] = set()
    by_norm: dict[str, list[MdxPiece]] = {}
    for piece in next_pieces:
        if not piece.mappable:
            continue
        norm = _norm_identity(piece.text)
        if norm:
            by_norm.setdefault(norm, []).append(piece)

    matched_by_claim: dict[str, Claim] = {}
    unmatched_claims: list[Claim] = []
    exact_same_page = 0
    moved_cross_page = 0
    human_edited = 0

    # Pass 1: anchor all exact matches first so edited paragraphs never steal untouched paragraphs.
    for claim in prev_claims:
        norm = _norm_identity(claim.text)
        cands = [p for p in by_norm.get(norm, ()) if p.piece_id not in used_piece_ids]
        same_hit = next((p for p in cands if p.page == claim.page), None)
        if same_hit is not None:
            used_piece_ids.add(same_hit.piece_id)
            exact_same_page += 1
            matched_by_claim[claim.claim_id] = Claim(
                claim_id=claim.claim_id,
                page=same_hit.page,
                line=same_hit.start_line,
                end_line=same_hit.end_line,
                state=claim.state,
                text=claim.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
                prose_ref=claim.prose_ref,
                pending_run_id=claim.pending_run_id,
                prev_state=claim.prev_state,
                heading_path=same_hit.heading_path,
                reason=claim.reason,
            )
        elif cands:
            moved = cands[0]
            used_piece_ids.add(moved.piece_id)
            moved_cross_page += 1
            matched_by_claim[claim.claim_id] = Claim(
                claim_id=claim.claim_id,
                page=moved.page,
                line=moved.start_line,
                end_line=moved.end_line,
                state=claim.state,
                text=claim.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
                prose_ref=claim.prose_ref,
                pending_run_id=claim.pending_run_id,
                prev_state=claim.prev_state,
                heading_path=moved.heading_path,
                reason=claim.reason,
            )
        else:
            unmatched_claims.append(claim)

    # Pass 2: soft-drift similarity match on remaining unmatched claims -> `unverified_human`.
    retired_ids: list[str] = []
    for claim in unmatched_claims:
        best_piece: MdxPiece | None = None
        best_score = 0.0
        for piece in next_pieces:
            if not piece.mappable or piece.piece_id in used_piece_ids:
                continue
            threshold = 0.36 if piece.page == claim.page else 0.65
            sim = _soft_drift_similarity(claim.text, piece.text)
            if sim >= threshold and sim > best_score:
                best_piece = piece
                best_score = sim
        if best_piece is not None:
            used_piece_ids.add(best_piece.piece_id)
            human_edited += 1
            matched_by_claim[claim.claim_id] = Claim(
                claim_id=claim.claim_id,
                page=best_piece.page,
                line=best_piece.start_line,
                end_line=best_piece.end_line,
                state=ClaimState.UNVERIFIED_HUMAN,
                text=best_piece.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
                prose_ref=claim.prose_ref,
                pending_run_id=claim.pending_run_id,
                prev_state=claim.state,
                heading_path=best_piece.heading_path,
                reason=claim.reason,
            )
        else:
            retired_ids.append(claim.claim_id)

    ordered_reconciled = tuple(matched_by_claim[c.claim_id] for c in prev_claims if c.claim_id in matched_by_claim)
    unmapped = tuple(p for p in next_pieces if p.mappable and p.piece_id not in used_piece_ids)
    return HumanDriftReconciliation(
        reconciled_claims=ordered_reconciled,
        retired_claim_ids=tuple(retired_ids),
        unmapped_pieces=unmapped,
        exact_same_page=exact_same_page,
        moved_cross_page=moved_cross_page,
        human_edited=human_edited,
    )


def _normalize_grouped_numbers(text: str) -> str:
    return re.sub(
        r"\b\d{1,3}(?:[,_]\d{3})+\b",
        lambda m: m.group(0).replace(",", "").replace("_", ""),
        text,
    )


def extract_query_tokens(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    stripped_links = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    stripped_links = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", stripped_links)
    stripped_links = re.sub(r"<Link\b[^>]*>([\s\S]*?)</Link>", r"\1", stripped_links, flags=re.IGNORECASE)
    normalized = _normalize_grouped_numbers(stripped_links)

    exact: list[str] = []
    for route_match in re.finditer(r"(?<![A-Za-z0-9_])(/[A-Za-z0-9_./{}:-]{3,})", normalized):
        route = route_match.group(1).rstrip(".,)")
        if "/" in route[1:]:
            exact.append(route)

    for bold_match in re.finditer(r"\*\*([^*\n`]{3,60})\*\*", normalized):
        for seg in bold_match.group(1).split(">"):
            words = seg.strip().rstrip(":").split()
            if 2 <= len(words) <= 5:
                exact.append(" ".join(words))

    for code_match in re.finditer(r"`([^`\n]{2,80})`", normalized):
        span = code_match.group(1).strip()
        if span.startswith("/") and "/" in span[1:]:
            exact.append(span)
        for ident in re.findall(r"[$A-Za-z_][A-Za-z0-9_$-]{1,}|\b\d+\b", span):
            exact.append(ident)

    without_routes = re.sub(r"(?<![A-Za-z0-9_])/[A-Za-z0-9_./{}:-]{3,}", " ", normalized)
    without_list_nums = re.sub(r"^\s*\d+[.)]\s+", " ", without_routes, flags=re.MULTILINE)
    for num_match in re.finditer(r"(?<![A-Za-z0-9_/-])\d+(?![A-Za-z0-9_/-])", without_list_nums):
        exact.append(num_match.group(0))

    general: list[str] = []
    for word in re.findall(r"[$A-Za-z_][A-Za-z0-9_$-]{1,}|(?<![A-Za-z0-9_/-])\d+(?![A-Za-z0-9_/-])", without_list_nums):
        low = word.lower()
        if low not in STOPWORDS:
            general.append(low)

    dedup_exact = tuple(dict.fromkeys(exact))
    dedup_general = tuple(dict.fromkeys(general))
    return dedup_exact, dedup_general


def _fts_safe_token(token: str) -> str:
    cleaned = token.replace('"', '""')
    return f'"{cleaned}"'


def _expand_index_subtokens(text: str) -> str:
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    de_dollar = camel_split.replace("$", " ")
    snake_words = de_dollar.replace("_", " ").replace("-", " ")
    suffix_pairs: list[str] = []
    for ident in re.findall(r"[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+", de_dollar):
        parts = ident.split("_")
        for idx in range(1, len(parts)):
            suffix_pairs.append("_".join(parts[idx:]))
    return f"{text} {camel_split} {de_dollar} {snake_words} {' '.join(suffix_pairs)}"


class FactsSearchIndex:
    """Ephemeral SQLite FTS5 lexical and exact-identifier search over product facts."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._conn = sqlite3.connect(self._db_path)
        self._facts_by_code: dict[str, Fact] = {}
        self._conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5("
            "code UNINDEXED, surface UNINDEXED, symbol, path, summary, quote, norm_text, "
            "tokenize=\"unicode61 tokenchars '_-$'\""
            ")"
        )

    @classmethod
    def from_register(
        cls,
        register: FactsRegister,
        db_path: str | Path = ":memory:",
    ) -> FactsSearchIndex:
        idx = cls(db_path=db_path)
        rows: list[tuple[str, str, str, str, str, str, str]] = []
        for code in sorted(register.facts):
            fact = register.facts[code]
            idx._facts_by_code[code] = fact
            symbols = " ".join(p.symbol.replace(".", " ") + " " + p.symbol for p in fact.pins)
            paths = " ".join(p.path for p in fact.pins)
            quotes = " ".join(p.quote for p in fact.pins)
            norm_blob = _expand_index_subtokens(
                _normalize_grouped_numbers(f"{fact.code} {symbols} {paths} {fact.summary} {quotes}")
            )
            rows.append((fact.code, fact.surface.lower(), symbols, paths, fact.summary, quotes, norm_blob))
        if rows:
            idx._conn.executemany(
                "INSERT INTO facts_fts(code, surface, symbol, path, summary, quote, norm_text) VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            idx._conn.commit()
        return idx

    def search(
        self,
        query_text: str,
        *,
        surfaces: tuple[str, ...] = (),
        states: tuple[FactState, ...] = (),
        limit: int = 20,
    ) -> tuple[Fact, ...]:
        surf_filter = {s.lower() for s in surfaces}
        state_filter = set(states)
        exact_ids, general_terms = extract_query_tokens(query_text)

        fts_terms: list[str] = []
        for tok in (*exact_ids, *general_terms):
            for sub in re.findall(r"[$A-Za-z0-9_-]+", tok):
                fts_terms.append(_fts_safe_token(sub))
        dedup_fts = list(dict.fromkeys(fts_terms))

        scores: dict[str, float] = {}
        if dedup_fts:
            match_expr = " OR ".join(dedup_fts)
            cursor = self._conn.execute(
                "SELECT code, bm25(facts_fts, 0.0, 0.0, 6.0, 2.0, 4.0, 3.0, 2.0) "
                "FROM facts_fts WHERE facts_fts MATCH ? ORDER BY 2 LIMIT 200",
                (match_expr,),
            )
            for code, raw_bm25 in cursor.fetchall():
                scores[str(code)] = -float(raw_bm25)

        raw_q_low = _normalize_grouped_numbers(query_text).lower()
        for code, fact in self._facts_by_code.items():
            if surf_filter and fact.surface.lower() not in surf_filter:
                scores.pop(code, None)
                continue
            if state_filter and fact.state not in state_filter:
                scores.pop(code, None)
                continue
            hay = _normalize_grouped_numbers(
                f"{fact.code} {fact.summary} " + " ".join(f"{p.path} {p.symbol} {p.quote}" for p in fact.pins)
            ).lower()
            boost = 0.0
            if fact.code.lower() in raw_q_low:
                boost += 50.0
            for ex in exact_ids:
                if ex.lower() in hay:
                    boost += 15.0 if ex.startswith("/") or " " in ex else 6.0
            if boost > 0.0 or code in scores:
                scores[code] = scores.get(code, 0.0) + boost

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return tuple(self._facts_by_code[code] for code, _ in ranked[: max(1, limit)] if code in self._facts_by_code)

    def close(self) -> None:
        self._conn.close()


def compute_impact(
    register: FactsRegister,
    codes: Sequence[str],
    *,
    search_index: FactsSearchIndex | None = None,
) -> ImpactOutput:
    _ = search_index
    target_codes = set(codes)
    claims_by_page: dict[str, list[ImpactClaimHit]] = {}
    referenced_seams: set[str] = set()

    for claim in sorted(register.claims.values(), key=lambda c: (c.page, c.line, c.claim_id)):
        if not (set(claim.codes) & target_codes):
            continue
        claims_by_page.setdefault(claim.page, []).append(
            ImpactClaimHit(
                claim_id=claim.claim_id,
                line=claim.line,
                state=claim.state,
                text=claim.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
            )
        )
        referenced_seams.update(claim.cross_codes)

    seam_lookup: dict[str, SeamFact] = {sf.code: sf for items in register.seams.values() for sf in items}
    seam_hits = tuple(
        ImpactSeamHit(
            product=seam_lookup[sc].product,
            code=seam_lookup[sc].code,
            summary=seam_lookup[sc].summary,
        )
        for sc in sorted(referenced_seams)
        if sc in seam_lookup
    )
    pages = tuple(ImpactPage(page=page_path, claims=tuple(hits)) for page_path, hits in sorted(claims_by_page.items()))
    return ImpactOutput(pages=pages, seams=seam_hits)
