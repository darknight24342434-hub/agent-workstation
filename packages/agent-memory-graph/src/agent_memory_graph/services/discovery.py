from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agent_memory_graph.importers.files import TEXT_EXTENSIONS


SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}

SENSITIVE_NAME_MARKERS = {
    ".env",
    "auth.json",
    "token",
    "cookie",
    "secret",
    "credential",
    "password",
    "private_key",
    "id_ed25519",
}

KEYWORD_CATEGORIES = {
    "codex": "codex",
    "hermes": "hermes",
    "claude": "claude",
    "gemini": "gemini",
    "chatgpt": "chatgpt",
    "opencloud": "open_cloud_agent",
    "open_cloud": "open_cloud_agent",
    "open cloud": "open_cloud_agent",
    "agent": "agent_logs",
}


@dataclass(frozen=True)
class CandidateSpec:
    name: str
    category: str
    path: Path
    reason: str
    recommended_importer: str


@dataclass
class SourceCandidate:
    name: str
    category: str
    path: str
    exists: bool
    kind: str
    reason: str
    recommended_importer: str
    file_count: int = 0
    supported_text_count: int = 0
    total_bytes: int = 0
    sensitive_name_count: int = 0
    truncated: bool = False
    sample_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def known_candidate_specs(project_root: Path, include_wsl: bool = False) -> list[CandidateSpec]:
    home = Path.home()
    specs = [
        CandidateSpec(
            "agent_memory_graph_project",
            "local_project",
            project_root,
            "Current memory graph project.",
            "local_files",
        ),
        CandidateSpec(
            "all_project_folders",
            "local_projects",
            project_root.parent,
            "Parent directory of the current project.",
            "local_files_selective",
        ),
        CandidateSpec(
            "codex_home_global",
            "codex",
            home / ".codex",
            "Codex desktop/global state candidate.",
            "codex_threads",
        ),
        CandidateSpec(
            "codex_user_home",
            "codex",
            home / ".codex",
            "User Codex config/state candidate.",
            "codex_threads",
        ),
        CandidateSpec(
            "claude_user_home",
            "claude",
            home / ".claude",
            "Claude CLI/project state candidate.",
            "claude_export",
        ),
        CandidateSpec(
            "claude_projects_copy",
            "claude",
            project_root.parent / "claude-projects",
            "Optional Claude project exports directory.",
            "claude_export",
        ),
        CandidateSpec(
            "gemini_user_home",
            "gemini",
            home / ".gemini",
            "Gemini CLI state candidate.",
            "gemini_export",
        ),
        CandidateSpec(
            "playground",
            "agent_logs",
            home / "Documents" / "Playground",
            "User documents directory for optional agent logs.",
            "local_files_selective",
        ),
        CandidateSpec(
            "hermes_inventory",
            "hermes",
            home / "Documents" / "Playground" / "hermes-agent-inventory.md",
            "Optional Hermes inventory file.",
            "hermes_logs",
        ),
        CandidateSpec(
            "hermes_user_home",
            "hermes",
            home / ".hermes",
            "Hermes state directory.",
            "hermes_logs",
        ),
        CandidateSpec(
            "downloads_chatgpt_exports",
            "chatgpt",
            home / "Downloads",
            "Likely location for ChatGPT export zip/json files.",
            "chatgpt_export",
        ),
        CandidateSpec(
            "open_cloud_project",
            "open_cloud_agent",
            project_root.parent / "open-cloud-agent",
            "Optional Open Cloud Agent project directory.",
            "open_cloud_agent_logs",
        ),
    ]
    if include_wsl:
        wsl_root = os.environ.get("AMG_WSL_HERMES_ROOT")
        if wsl_root:
            specs.append(
                CandidateSpec(
                    "hermes_wsl",
                    "hermes",
                    Path(wsl_root).expanduser(),
                    "Hermes state directory configured by AMG_WSL_HERMES_ROOT.",
                    "hermes_logs",
                )
            )
    return specs


def classify_path(path: Path) -> str | None:
    text = str(path).lower()
    for marker, category in KEYWORD_CATEGORIES.items():
        if marker in text:
            return category
    return None


def classify_name(name: str) -> str | None:
    text = name.lower()
    for marker, category in KEYWORD_CATEGORIES.items():
        if marker in text:
            return category
    return None


def has_sensitive_name(path: Path) -> bool:
    name = path.name.lower()
    return any(marker in name for marker in SENSITIVE_NAME_MARKERS)


def summarize_path(path: Path, max_files: int = 2500) -> tuple[int, int, int, int, list[str], bool, list[str]]:
    file_count = 0
    supported_text_count = 0
    total_bytes = 0
    sensitive_name_count = 0
    samples: list[str] = []
    warnings: list[str] = []
    truncated = False

    try:
        if path.is_file():
            size = path.stat().st_size
            return (
                1,
                1 if path.suffix.lower() in TEXT_EXTENSIONS else 0,
                size,
                1 if has_sensitive_name(path) else 0,
                [str(path)],
                False,
                [],
            )
        if not path.is_dir():
            return (0, 0, 0, 0, [], False, [])

        for root, dirs, files in os.walk(path):
            dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
            for filename in files:
                file_path = Path(root) / filename
                file_count += 1
                if file_path.suffix.lower() in TEXT_EXTENSIONS:
                    supported_text_count += 1
                    if len(samples) < 8:
                        samples.append(str(file_path))
                if has_sensitive_name(file_path):
                    sensitive_name_count += 1
                try:
                    total_bytes += file_path.stat().st_size
                except OSError:
                    warnings.append(f"Could not stat: {file_path}")
                if file_count >= max_files:
                    truncated = True
                    return (
                        file_count,
                        supported_text_count,
                        total_bytes,
                        sensitive_name_count,
                        samples,
                        truncated,
                        warnings,
                    )
    except OSError as exc:
        warnings.append(str(exc))

    return file_count, supported_text_count, total_bytes, sensitive_name_count, samples, truncated, warnings


def candidate_from_spec(spec: CandidateSpec, max_files: int) -> SourceCandidate:
    exists = spec.path.exists()
    kind = "missing"
    if exists:
        kind = "file" if spec.path.is_file() else "directory" if spec.path.is_dir() else "other"

    candidate = SourceCandidate(
        name=spec.name,
        category=spec.category,
        path=str(spec.path),
        exists=exists,
        kind=kind,
        reason=spec.reason,
        recommended_importer=spec.recommended_importer,
    )
    if exists:
        (
            candidate.file_count,
            candidate.supported_text_count,
            candidate.total_bytes,
            candidate.sensitive_name_count,
            candidate.sample_files,
            candidate.truncated,
            candidate.warnings,
        ) = summarize_path(spec.path, max_files=max_files)
    return candidate


def find_keyword_candidates(
    roots: list[Path],
    max_depth: int = 3,
    max_entries: int = 1000,
    max_matches: int = 200,
) -> list[CandidateSpec]:
    found: dict[str, CandidateSpec] = {}
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        queue: list[tuple[Path, int]] = [(root, 0)]
        scanned = 0
        while queue and scanned < max_entries and len(found) < max_matches:
            current, depth = queue.pop(0)
            scanned += 1
            category = classify_name(current.name)
            if category:
                key = str(current).lower()
                found[key] = CandidateSpec(
                    name=f"keyword_{category}_{len(found) + 1}",
                    category=category,
                    path=current,
                    reason="Matched source keyword in path.",
                    recommended_importer=f"{category}_importer",
                )
            if depth >= max_depth:
                continue
            try:
                children = [child for child in current.iterdir() if child.is_dir() and child.name not in SKIP_DIRS]
            except OSError:
                continue
            for child in children:
                queue.append((child, depth + 1))
    return list(found.values())


def discover_sources(
    project_root: Path,
    include_wsl: bool = False,
    extra_roots: list[Path] | None = None,
    max_files_per_candidate: int = 2500,
    include_known: bool = True,
) -> list[SourceCandidate]:
    roots = []
    if include_known:
        roots.extend(
            [
                project_root.parent,
                Path.home() / ".codex",
                Path.home() / "Documents" / "Playground",
                Path.home() / ".hermes",
            ]
        )
    if extra_roots:
        roots.extend(extra_roots)

    specs = known_candidate_specs(project_root, include_wsl=include_wsl) if include_known else []
    specs.extend(find_keyword_candidates(roots))

    seen: set[str] = set()
    candidates: list[SourceCandidate] = []
    for spec in specs:
        key = str(spec.path).lower()
        if key in seen:
            continue
        seen.add(key)
        candidates.append(candidate_from_spec(spec, max_files=max_files_per_candidate))
    return candidates


def render_inventory_markdown(candidates: list[SourceCandidate]) -> str:
    now = datetime.now().isoformat(timespec="seconds")
    lines = [
        "# AgentMemoryGraph Source Inventory",
        "",
        f"- Generated at: {now}",
        f"- Candidate count: {len(candidates)}",
        "- Secret policy: paths and filenames only; secret values are not printed.",
        "",
        "## Summary",
        "",
        "| Exists | Category | Name | Files | Text files | Sensitive names | Path |",
        "| --- | --- | --- | ---: | ---: | ---: | --- |",
    ]
    for candidate in candidates:
        exists = "yes" if candidate.exists else "no"
        lines.append(
            f"| {exists} | {candidate.category} | {candidate.name} | "
            f"{candidate.file_count} | {candidate.supported_text_count} | "
            f"{candidate.sensitive_name_count} | `{candidate.path}` |"
        )

    lines.extend(["", "## Details", ""])
    for candidate in candidates:
        lines.extend(
            [
                f"### {candidate.name}",
                "",
                f"- Category: {candidate.category}",
                f"- Path: `{candidate.path}`",
                f"- Exists: {candidate.exists}",
                f"- Kind: {candidate.kind}",
                f"- Reason: {candidate.reason}",
                f"- Recommended importer: {candidate.recommended_importer}",
                f"- Files scanned: {candidate.file_count}",
                f"- Supported text files: {candidate.supported_text_count}",
                f"- Sensitive-looking filenames: {candidate.sensitive_name_count}",
                f"- Truncated scan: {candidate.truncated}",
            ]
        )
        if candidate.sample_files:
            lines.append("- Sample supported files:")
            for sample in candidate.sample_files:
                lines.append(f"  - `{sample}`")
        if candidate.warnings:
            lines.append("- Warnings:")
            for warning in candidate.warnings[:10]:
                lines.append(f"  - {warning}")
        lines.append("")
    return "\n".join(lines)


def write_inventory_report(exports_dir: Path, content: str) -> Path:
    exports_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = exports_dir / f"source-inventory-{timestamp}.md"
    path.write_text(content, encoding="utf-8")
    return path
