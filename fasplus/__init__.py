"""FAS+ — the reference implementation of the FAS+ programming language.

Pipeline: source -> tokens -> AST -> typed program -> bytecode -> VM.

The package is deliberately layered so that every stage can be imported and
tested in isolation (see `tests/`).
"""

__version__ = "0.3.0"
LANGUAGE_VERSION = "0.3"
