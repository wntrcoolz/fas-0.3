"""Source file handling and source spans for the FAS+ toolchain."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Span:
    """A byte/character range inside a single source file."""

    file: int
    start: int
    end: int

    def merge(self, other: "Span") -> "Span":
        if self.file != other.file:
            return self
        return Span(self.file, min(self.start, other.start), max(self.end, other.end))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Span({self.file}, {self.start}..{self.end})"


NO_SPAN = Span(-1, 0, 0)


class SourceMap:
    """Owns every source file that takes part in a compilation."""

    def __init__(self) -> None:
        self.files: list["SourceFile"] = []

    def add(self, name: str, text: str) -> int:
        file_id = len(self.files)
        self.files.append(SourceFile(name, text))
        return file_id

    def get(self, file_id: int) -> "SourceFile":
        return self.files[file_id]


class SourceFile:
    """A named source file with line/column lookup."""

    __slots__ = ("name", "text", "line_starts", "file_id")

    def __init__(self, name: str, text: str) -> None:
        self.name = name
        self.text = text
        self.file_id = -1
        starts = [0]
        for index, char in enumerate(text):
            if char == "\n":
                starts.append(index + 1)
        self.line_starts = starts

    def line_col(self, offset: int) -> tuple[int, int]:
        """Return a 1-based (line, column) pair for a character offset."""
        offset = max(0, min(offset, len(self.text)))
        lo, hi = 0, len(self.line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1, offset - self.line_starts[lo] + 1

    def line_text(self, line: int) -> str:
        if line < 1 or line > len(self.line_starts):
            return ""
        start = self.line_starts[line - 1]
        end = self.line_starts[line] - 1 if line < len(self.line_starts) else len(self.text)
        return self.text[start:end].rstrip("\r")
