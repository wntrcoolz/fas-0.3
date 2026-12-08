"""Diagnostics: structured, teaching-oriented compiler messages.

Every diagnostic has a stable code (for example ``E0301``), a primary message
that describes the problem in plain English, optional labelled source spans,
and optional ``help`` text that explains how to fix the problem.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from enum import Enum

from .source import NO_SPAN, SourceMap, Span

# ANSI colours (disabled when not writing to a terminal or when NO_COLOR is set)
_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_RED = "\x1b[31m"
_YELLOW = "\x1b[33m"
_BLUE = "\x1b[34m"
_CYAN = "\x1b[36m"
_DIM = "\x1b[2m"


class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    NOTE = "note"


def colors_enabled(stream=None) -> bool:
    import os

    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FAS_COLOR") == "always":
        return True
    stream = stream or sys.stderr
    return bool(getattr(stream, "isatty", lambda: False)())


@dataclass(slots=True)
class Label:
    span: Span
    message: str = ""


@dataclass(slots=True)
class Diagnostic:
    code: str
    message: str
    severity: Severity = Severity.ERROR
    labels: list[Label] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    help: str | None = None

    @property
    def is_error(self) -> bool:
        return self.severity is Severity.ERROR


class DiagnosticBag:
    """Collects diagnostics produced by a compilation phase."""

    def __init__(self) -> None:
        self.items: list[Diagnostic] = []

    def error(
        self,
        code: str,
        message: str,
        span: Span | None = None,
        label: str = "",
        help: str | None = None,
        notes: list[str] | None = None,
    ) -> Diagnostic:
        labels = [Label(span, label)] if span is not None and span != NO_SPAN else []
        diag = Diagnostic(code, message, Severity.ERROR, labels, list(notes or []), help)
        self.items.append(diag)
        return diag

    def warning(
        self,
        code: str,
        message: str,
        span: Span | None = None,
        label: str = "",
        help: str | None = None,
    ) -> Diagnostic:
        labels = [Label(span, label)] if span is not None and span != NO_SPAN else []
        diag = Diagnostic(code, message, Severity.WARNING, labels, [], help)
        self.items.append(diag)
        return diag

    def extend(self, other: "DiagnosticBag") -> None:
        self.items.extend(other.items)

    @property
    def has_errors(self) -> bool:
        return any(d.is_error for d in self.items)

    @property
    def error_count(self) -> int:
        return sum(1 for d in self.items if d.is_error)

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self):
        return iter(self.items)


def _gutter_width(number: int) -> int:
    return len(str(number))


def render(diag: Diagnostic, sources: SourceMap, color: bool = False) -> str:
    """Render a diagnostic in the rustc-style caret format used by ``fas``."""
    if color:
        sev_color = _RED if diag.severity is Severity.ERROR else _YELLOW
        if diag.severity is Severity.NOTE:
            sev_color = _CYAN
        head = f"{sev_color}{_BOLD}{diag.severity.value}{_RESET}{_BOLD}[{diag.code}]{_RESET}{_BOLD}: {diag.message}{_RESET}"
    else:
        head = f"{diag.severity.value}[{diag.code}]: {diag.message}"
    lines = [head]

    # Group labels by file so multi-file diagnostics render sensibly.
    by_file: dict[int, list[Label]] = {}
    for label in diag.labels:
        if label.span == NO_SPAN or label.span.file < 0 or label.span.file >= len(sources.files):
            continue
        by_file.setdefault(label.span.file, []).append(label)

    for file_id, labels in by_file.items():
        source = sources.get(file_id)
        labels.sort(key=lambda l: l.span.start)
        first = labels[0].span
        line, col = source.line_col(first.start)
        if color:
            lines.append(f" {_BLUE}{_BOLD}-->{_RESET} {source.name}:{line}:{col}")
        else:
            lines.append(f" --> {source.name}:{line}:{col}")

        rendered_lines: set[int] = set()
        for label in labels:
            lline, lcol = source.line_col(label.span.start)
            if lline in rendered_lines:
                continue
            rendered_lines.add(lline)
            text = source.line_text(lline)
            width = _gutter_width(lline)
            gutter = " " * width
            bar = "|" if not color else f"{_BLUE}{bar_text()}{_RESET}"
            lines.append(f"{gutter} {bar}")
            prefix = f"{lline:>{width}} {bar} "
            lines.append(prefix + text)
            end_line, end_col = source.line_col(label.span.end)
            if end_line != lline:
                end_col = lcol + 1
            length = max(1, end_col - lcol)
            underline = " " * (lcol - 1) + "^" * min(length, max(1, len(text) - lcol + 1))
            marker = "└─" if label.message else ""
            msg = f" {label.message}" if label.message else ""
            if color:
                lines.append(f"{gutter} {bar} {_RED}{underline}{_RESET}{_CYAN}{msg}{_RESET}")
            else:
                lines.append(f"{gutter} {bar} {underline}{msg if not marker else marker + msg}")
        lines.append(f"{' ' * _gutter_width(line)} {bar}")

    for note in diag.notes:
        if color:
            lines.append(f" {_CYAN}note{_RESET}: {note}")
        else:
            lines.append(f" note: {note}")
    if diag.help:
        if color:
            lines.append(f" {_CYAN}{_BOLD}help{_RESET}: {diag.help}")
        else:
            lines.append(f" help: {diag.help}")
    return "\n".join(lines)


def bar_text() -> str:
    return "|"


def print_diagnostics(diagnostics: DiagnosticBag, sources: SourceMap, stream=None, limit: int | None = None) -> None:
    stream = stream or sys.stderr
    color = colors_enabled(stream)
    items = list(diagnostics.items)
    if limit is not None:
        items = items[:limit]
    for diag in items:
        stream.write(render(diag, sources, color) + "\n\n")
    errors = diagnostics.error_count
    warnings = len(diagnostics.items) - errors
    if errors or warnings:
        parts = []
        if errors:
            parts.append(f"{errors} error{'s' if errors != 1 else ''}")
        if warnings:
            parts.append(f"{warnings} warning{'s' if warnings != 1 else ''}")
        stream.write(", ".join(parts) + "\n")
