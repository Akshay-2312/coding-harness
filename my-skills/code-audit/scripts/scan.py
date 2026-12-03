"""Scan a file or directory for markers, complexity hotspots, and common footguns."""

from __future__ import annotations

import ast
import os
import re
import sys

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "skills",
    "my-skills",
    ".pytest_cache",
}
SOURCE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs"}
MAX_ENTRIES = 25
LARGE_FILE_LINES = 300
LONG_FUNC_LINES = 50

MARKER_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX|BUG)\b", re.IGNORECASE)
BARE_EXCEPT_RE = re.compile(r"^\s*except\s*:")
EVAL_EXEC_RE = re.compile(r"\b(eval|exec)\s*\(")
SECRET_RE = re.compile(
    r"""(?i)\b(api_key|secret|password|token)\s*[:=]\s*["']([^"']{8,})["']"""
)
PLACEHOLDER_SUBSTRINGS = (
    "your_",
    "example",
    "test-key",
    "mock",
    "dummy",
    "changeme",
    "placeholder",
)


def _iter_source_files(target: str) -> list[str]:
    """Collect sorted source file paths under target (or target itself if a file)."""
    if os.path.isfile(target):
        return [target]

    collected: list[str] = []
    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(
            d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
        )
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() in SOURCE_EXTS:
                collected.append(os.path.join(root, name))
    return sorted(collected)


def _rel_display(path: str, target: str) -> str:
    """Format path relative to target (or basename for single-file targets)."""
    if os.path.isfile(target):
        return path.replace("\\", "/")
    rel = os.path.relpath(path, target)
    return rel.replace("\\", "/")


def _print_section(title: str, items: list[str]) -> None:
    """Print a section header with up to MAX_ENTRIES sorted items."""
    print(f"\n{title} ({len(items)}):")
    if not items:
        print("  (none)")
        return
    for item in items[:MAX_ENTRIES]:
        print(f"  - {item}")
    if len(items) > MAX_ENTRIES:
        print(f"  ... (showing first {MAX_ENTRIES} of {len(items)})")


def scan_target(target: str) -> int:
    """Scan target and print a structured audit report."""
    if not os.path.exists(target):
        print(f"Error: target not found: {target}", file=sys.stderr)
        return 1

    files = _iter_source_files(target)
    markers: list[str] = []
    hotspots: list[str] = []
    footguns: list[str] = []

    for path in files:
        rel = _rel_display(path, target)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            footguns.append(f"{rel}:1: could not read file ({e})")
            continue

        lines = text.splitlines()
        if len(lines) > LARGE_FILE_LINES:
            hotspots.append(f"{rel} ({len(lines)} lines)")

        is_py = os.path.splitext(path)[1].lower() == ".py"
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if MARKER_RE.search(line):
                markers.append(f"{rel}:{lineno}: {stripped[:120]}")
            if is_py and BARE_EXCEPT_RE.match(line):
                footguns.append(f"{rel}:{lineno}: bare except: clause")
            if EVAL_EXEC_RE.search(line):
                footguns.append(f"{rel}:{lineno}: eval/exec call ({stripped[:80]})")
            secret_match = SECRET_RE.search(line)
            if secret_match:
                val_lower = secret_match.group(2).lower()
                if not any(ph in val_lower for ph in PLACEHOLDER_SUBSTRINGS):
                    footguns.append(
                        f"{rel}:{lineno}: possible hardcoded {secret_match.group(1)}"
                    )

        if is_py:
            try:
                tree = ast.parse(text, filename=path)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        end = getattr(node, "end_lineno", None)
                        if end is not None:
                            span = end - node.lineno + 1
                            if span > LONG_FUNC_LINES:
                                hotspots.append(
                                    f"{rel}:{node.lineno} def {node.name}() ({span} lines)"
                                )

    markers.sort()
    hotspots.sort()
    footguns.sort()

    print(f"TARGET: {target}")
    print(f"FILES SCANNED: {len(files)}")
    _print_section("MARKERS", markers)
    _print_section("HOTSPOTS", hotspots)
    _print_section("FOOTGUNS", footguns)
    print(
        f"\nSUMMARY: {len(files)} files scanned, "
        f"{len(markers)} markers, {len(hotspots)} hotspots, {len(footguns)} footguns."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = sys.argv[1:] if argv is None else argv
    target = args[0] if args else "."
    return scan_target(target)


if __name__ == "__main__":
    sys.exit(main())
