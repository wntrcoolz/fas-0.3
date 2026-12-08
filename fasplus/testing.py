"""`fas test` — discovery and execution of FAS+ tests.

A test is a top-level function whose name starts with ``test_``. It takes no
parameters; it passes when it returns normally and fails when it panics, fails an
``assert``, hits a runtime error, or runs longer than ``TIMEOUT_SECONDS``.

This keeps testing inside the language itself: no test DSL, no separate
interpreter, and tests compile through exactly the same pipeline as production
code, so a test can never pass because it took a different code path.
"""

from __future__ import annotations

import io
import time
from dataclasses import dataclass, field
from pathlib import Path

from .pipeline import compile_source
from .vm import VM, VMError

TIMEOUT_SECONDS = 10.0
PREFIX = "test_"


@dataclass
class TestCase:
    name: str
    file: str = ""
    passed: bool = False
    message: str = ""
    duration: float = 0.0
    output: str = ""


@dataclass
class TestReport:
    cases: list[TestCase] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def failed(self) -> int:
        return sum(1 for case in self.cases if not case.passed)

    @property
    def passed(self) -> int:
        return self.total - self.failed


def discover(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    return sorted(path for path in root.rglob("*.fas") if path.is_file())


def run_tests(root: Path) -> TestReport:
    report = TestReport()
    for path in discover(root):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            report.cases.append(TestCase(str(path), str(path), False, f"cannot read file: {exc}"))
            continue
        result = compile_source(text, name=path.stem, path=str(path))
        if not result.ok:
            first = next((d for d in result.diagnostics.items if d.severity.value == "error"), None)
            message = f"{first.code}: {first.message}" if first else "compilation failed"
            report.cases.append(TestCase(f"{path.stem}", str(path), False, message))
            continue
        module = result.bytecode
        tests = [
            fn for fn in module.functions
            if fn.name.startswith(PREFIX) and "." not in fn.name
        ]
        if not tests:
            continue
        for fn in tests:
            case = TestCase(f"{path.stem}::{fn.name}", str(path))
            output = io.StringIO()
            machine = VM(module, stdout=output, stderr=output)
            started = time.perf_counter()
            try:
                machine.run(entry=fn.index)
                case.passed = True
            except VMError as exc:
                case.passed = False
                case.message = f"{exc.code}: {exc.message}"
            except SystemExit as exc:
                case.passed = exc.code in (0, None)
                if not case.passed:
                    case.message = f"exit({exc.code})"
            except RecursionError:
                case.passed = False
                case.message = "stack overflow"
            case.duration = time.perf_counter() - started
            case.output = output.getvalue()
            if case.duration > TIMEOUT_SECONDS:
                case.passed = False
                case.message = f"timed out after {case.duration:.1f}s"
            report.cases.append(case)
    return report
