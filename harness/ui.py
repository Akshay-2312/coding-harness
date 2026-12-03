"""Optional Rich terminal UI for interactive chat sessions (Parrot Green & Red)."""

from __future__ import annotations

import contextlib
import getpass
import os
import sys
import urllib.parse
from collections.abc import Iterator
from typing import Any

try:
    from rich import box
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    box = None  # type: ignore[assignment]
    Console = Any  # type: ignore[assignment,misc]
    Markdown = None  # type: ignore[assignment,misc]
    Panel = None  # type: ignore[assignment,misc]
    Rule = None  # type: ignore[assignment,misc]
    Table = None  # type: ignore[assignment,misc]
    Text = None  # type: ignore[assignment,misc]
    RICH_AVAILABLE = False

PARROT_GREEN = "#3F9B58"
PARROT_RED = "#D64545"

BORDER = PARROT_GREEN
ACCENT = PARROT_RED
MUTED = "#7D8590"
SAGE = PARROT_GREEN
AMBER = "#C9923E"
ERROR = PARROT_RED

MASCOT_UTF8: tuple[tuple[tuple[str, str], ...], ...] = (
    (("   ▄▄██▄  ", f"bold {PARROT_GREEN}"),),
    (("  ██", f"bold {PARROT_GREEN}"), ("●", "bold"), ("███", f"bold {PARROT_GREEN}"), ("▀▄", f"bold {PARROT_RED}")),
    ((" ▄██████▀ ", f"bold {PARROT_GREEN}"),),
    (("▄█████▀   ", f"bold {PARROT_GREEN}"),),
    (("▀   ", f"bold {PARROT_GREEN}"), ("▀ ▀   ", f"bold {PARROT_RED}")),
)

MASCOT_ASCII: tuple[tuple[tuple[str, str], ...], ...] = (
    (("   .--.  ", f"bold {PARROT_GREEN}"),),
    (("  ( ", f"bold {PARROT_GREEN}"), ("o", "bold"), (" )", f"bold {PARROT_GREEN}"), ("> ", f"bold {PARROT_RED}")),
    ((" /    /  ", f"bold {PARROT_GREEN}"),),
    (("/___ /   ", f"bold {PARROT_GREEN}"),),
    (("  ", ""), ("^ ^    ", f"bold {PARROT_RED}")),
)

RICH_ENABLED = False
_OUT_CONSOLE: Any = None
_ERR_CONSOLE: Any = None
_SPINNER_DEPTH = 0


def set_rich_mode(interactive: bool) -> bool:
    """Enable Rich UI only for real interactive TTY chat sessions with color allowed."""
    global RICH_ENABLED, _OUT_CONSOLE, _ERR_CONSOLE, _SPINNER_DEPTH
    _SPINNER_DEPTH = 0
    enabled = (
        RICH_AVAILABLE
        and interactive
        and os.environ.get("HARNESS_TEST") != "1"
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM", "").strip().lower() != "dumb"
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and sys.stderr.isatty()
    )
    if enabled:
        _OUT_CONSOLE = Console(highlight=False)
        _ERR_CONSOLE = Console(stderr=True, highlight=False)
        RICH_ENABLED = True
    else:
        _OUT_CONSOLE = None
        _ERR_CONSOLE = None
        RICH_ENABLED = False
    return RICH_ENABLED


def _is_utf8_console(console: Any) -> bool:
    """Return True when the target console supports UTF-8 box/block characters."""
    encoding = (getattr(console, "encoding", None) or "").lower()
    return encoding.startswith("utf") and not getattr(console, "legacy_windows", False)


def _sync_console_width(console: Any) -> int:
    """Refresh console.width from live OS terminal size (ignoring stale COLUMNS env)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            cols = os.get_terminal_size(stream.fileno()).columns
        except (OSError, ValueError, AttributeError):
            continue
        if cols >= 20:
            console.width = cols
            return cols
    return getattr(console, "width", 80) or 80


def _shorten_cwd(cwd: str) -> str:
    """Shorten home directory prefix to ~ using forward slashes for clean display."""
    home = os.path.expanduser("~")
    cwd_norm = os.path.normcase(os.path.abspath(cwd))
    home_norm = os.path.normcase(os.path.abspath(home))
    if cwd_norm == home_norm:
        return "~"
    if cwd_norm.startswith(home_norm + os.sep):
        rest = cwd[len(home):].lstrip("\\/")
        return ("~/" + rest).replace("\\", "/")
    return cwd.replace("\\", "/")


def _extract_host(base_url: str) -> str:
    """Extract netloc host from base_url safely."""
    parsed = urllib.parse.urlparse(base_url)
    return parsed.netloc or base_url


def render_welcome_banner(
    model: str,
    base_url: str,
    cwd: str,
    skills: dict[str, dict],
    has_agents_md: bool,
    auto_approve: bool,
    console: Any = None,
) -> None:
    """Render the two-column (or stacked) Warm Copper & Sage welcome card."""
    target = console if console is not None else (_OUT_CONSOLE if RICH_ENABLED else None)
    if target is None or not RICH_AVAILABLE:
        return

    try:
        if console is None:
            _sync_console_width(target)
        utf8_ok = _is_utf8_console(target)
        user = getpass.getuser() or "there"
        host = _extract_host(base_url)
        short_cwd = _shorten_cwd(cwd)

        # Left pane: greeting, pixel mascot, model/host, cwd
        left = Table.grid(padding=(0, 0))
        left.add_column(justify="center")
        left.add_row(Text(f"Welcome back {user}!", style="bold"))
        left.add_row(Text(""))
        mascot = MASCOT_UTF8 if utf8_ok else MASCOT_ASCII
        for row in mascot:
            left.add_row(Text.assemble(*row))
        left.add_row(Text(""))
        left.add_row(Text(f"{model} · {host}", style=MUTED))
        left.add_row(Text(short_cwd, style=MUTED))

        # Right pane: tips + workspace/skills status
        right = Table.grid(padding=(0, 0), expand=True)
        right.add_column(ratio=1)
        right.add_row(Text("Tips for getting started", style=f"bold {ACCENT}"))
        right.add_row(Text("Run /help for built-in commands & loaded skills", style=MUTED))
        right.add_row(Text("Use /tokens and /compact to manage context", style=MUTED))
        if not has_agents_md:
            right.add_row(Text("Add AGENTS.md to pass project rules automatically", style=MUTED))
        right.add_row(Rule(style=MUTED))
        right.add_row(Text("Workspace & skills", style=f"bold {ACCENT}"))

        if skills:
            names = sorted(skills)
            shown = [f"/{n}" for n in names[:5]]
            suffix = f" (+{len(names) - 5} more)" if len(names) > 5 else ""
            right.add_row(Text("Skills: " + ", ".join(shown) + suffix, style=SAGE))
        else:
            right.add_row(Text("Skills: none found in ./skills/", style=MUTED))

        agents_label = "detected" if has_agents_md else "not found"
        agents_style = SAGE if has_agents_md else MUTED
        right.add_row(Text(f"AGENTS.md: {agents_label}", style=agents_style))

        perm_label = "auto-approve (--yes)" if auto_approve else "interactive [y/N]"
        perm_style = AMBER if auto_approve else MUTED
        right.add_row(Text(f"Permissions: {perm_label}", style=perm_style))

        width = getattr(target, "width", 80) or 80
        if width >= 76:
            body = Table.grid(padding=(0, 2), expand=True)
            body.add_column(ratio=4, justify="center")
            body.add_column(width=1)
            body.add_column(ratio=5)
            div_char = "│" if utf8_ok else "|"
            divider = Text("\n".join(div_char for _ in range(10)), style=MUTED)
            body.add_row(left, divider, right)
        else:
            body = Table.grid(padding=(1, 0), expand=True)
            body.add_column(ratio=1)
            body.add_row(left)
            body.add_row(Rule(style=MUTED))
            body.add_row(right)

        panel = Panel(
            body,
            box=box.ROUNDED if utf8_ok else box.ASCII,
            border_style=BORDER,
            title=Text(" Harness ", style=f"bold {BORDER}"),
            title_align="left",
            padding=(1, 2),
        )
        target.print(panel)
    except (OSError, UnicodeEncodeError):
        pass


def prompt_user_input(tokens: int, limit: int, auto_approve: bool) -> str:
    """Render the framed footer bar and read one input line from stdin."""
    if not RICH_ENABLED or _OUT_CONSOLE is None:
        return input("> " if sys.stdin.isatty() else "")

    try:
        _sync_console_width(_OUT_CONSOLE)
        utf8_ok = _is_utf8_console(_OUT_CONSOLE)
        _OUT_CONSOLE.print(Rule(style=MUTED))
        footer = Table.grid(expand=True)
        footer.add_column(justify="left", ratio=1)
        footer.add_column(justify="right")
        right_parts: list[tuple[str, str]] = [(f"~{tokens:,} / {limit:,} tok", MUTED)]
        if auto_approve:
            right_parts.append((" · --yes", AMBER))
        footer.add_row(
            Text("? /help · /tokens · /compact · /clear · /exit", style=MUTED),
            Text.assemble(*right_parts),
        )
        _OUT_CONSOLE.print(footer)
        chevron = "❯ " if utf8_ok else "> "
        _OUT_CONSOLE.print(Text(chevron, style=f"bold {ACCENT}"), end="")
    except (OSError, UnicodeEncodeError):
        print("> ", end="", flush=True)
    return input("")


@contextlib.contextmanager
def thinking_status(message: str = "Thinking...") -> Iterator[None]:
    """Show a re-entrant stderr spinner while waiting on an LLM HTTP request."""
    global _SPINNER_DEPTH
    if not RICH_ENABLED or _ERR_CONSOLE is None or _SPINNER_DEPTH > 0:
        yield
        return

    spinner = "dots" if _is_utf8_console(_ERR_CONSOLE) else "line"
    _SPINNER_DEPTH += 1
    try:
        with _ERR_CONSOLE.status(Text(message, style=MUTED), spinner=spinner, spinner_style=BORDER):
            yield
    except (OSError, UnicodeEncodeError):
        yield
    finally:
        _SPINNER_DEPTH -= 1


def render_reply(text: str) -> None:
    """Render the assistant reply to stdout as foreground-styled Markdown."""
    if not RICH_ENABLED or _OUT_CONSOLE is None or not text.strip():
        print(text)
        return
    try:
        _sync_console_width(_OUT_CONSOLE)
        _OUT_CONSOLE.print(Markdown(text, code_theme="default"))
    except Exception:
        print(text)


def render_tool_call(name: str, preview: str) -> None:
    """Render a tool invocation trace to stderr in sage green."""
    if not RICH_ENABLED or _ERR_CONSOLE is None:
        print(f"  -> {name}({preview})", file=sys.stderr)
        return
    try:
        arrow = "  → " if _is_utf8_console(_ERR_CONSOLE) else "  -> "
        _ERR_CONSOLE.print(
            Text.assemble(
                (arrow, SAGE),
                (name, f"bold {SAGE}"),
                (f"({preview})", MUTED),
            )
        )
    except (OSError, UnicodeEncodeError):
        print(f"  -> {name}({preview})", file=sys.stderr)


def render_permission_prompt(question: str) -> None:
    """Render an amber permission prompt on stderr without reading stdin."""
    safe_q = question.replace("\x1b", "").replace("\r", " ")
    if not RICH_ENABLED or _ERR_CONSOLE is None:
        print(f"{safe_q} [y/N] ", end="", file=sys.stderr, flush=True)
        return
    try:
        _sync_console_width(_ERR_CONSOLE)
        utf8_ok = _is_utf8_console(_ERR_CONSOLE)
        panel = Panel(
            Text(safe_q),
            box=box.ROUNDED if utf8_ok else box.ASCII,
            border_style=AMBER,
            title=Text(" Permission ", style=f"bold {AMBER}"),
            title_align="left",
            padding=(0, 1),
        )
        _ERR_CONSOLE.print(panel)
        _ERR_CONSOLE.print(Text("Allow? [y/N] ", style=f"bold {AMBER}"), end="")
        sys.stderr.flush()
    except (OSError, UnicodeEncodeError):
        print(f"{safe_q} [y/N] ", end="", file=sys.stderr, flush=True)


def render_usage(usage_line: str) -> None:
    """Render token usage metadata to stderr without markup interpretation."""
    if not RICH_ENABLED or _ERR_CONSOLE is None:
        print(usage_line, file=sys.stderr)
        return
    try:
        _ERR_CONSOLE.print(Text(usage_line, style=MUTED))
    except (OSError, UnicodeEncodeError):
        print(usage_line, file=sys.stderr)


def render_info(text: str) -> None:
    """Render informational slash-command output to stdout."""
    if not RICH_ENABLED or _OUT_CONSOLE is None:
        print(text)
        return
    try:
        _sync_console_width(_OUT_CONSOLE)
        _OUT_CONSOLE.print(Text(text, style=SAGE))
    except (OSError, UnicodeEncodeError):
        print(text)


def render_warning(text: str) -> None:
    """Render a warning message to stderr."""
    if not RICH_ENABLED or _ERR_CONSOLE is None:
        print(text, file=sys.stderr)
        return
    try:
        _ERR_CONSOLE.print(Text(text, style=AMBER))
    except (OSError, UnicodeEncodeError):
        print(text, file=sys.stderr)


def render_error(text: str) -> None:
    """Render an error message prefixed with 'Error: ' to stderr safely."""
    if not RICH_ENABLED or _ERR_CONSOLE is None:
        print(f"Error: {text}", file=sys.stderr)
        return
    try:
        _ERR_CONSOLE.print(Text.assemble(("Error: ", f"bold {ERROR}"), (str(text), ERROR)))
    except Exception:
        print(f"Error: {text}", file=sys.stderr)
