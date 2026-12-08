"""`fas` — the FAS+ command line tool.

Subcommands
-----------
``fas run FILE``        compile and execute a program
``fas check FILE``      type-check without running
``fas build FILE``      compile to a portable ``.fasc`` bytecode file
``fas disasm FILE``     print disassembly (``--json`` for machine use)
``fas fmt FILE...``     format source files
``fas lint FILE...``    static analysis warnings
``fas test [DIR]``      discover and run `test` blocks
``fas doc DIR``         generate HTML documentation
``fas new NAME``        scaffold a project
``fas add PKG``         record a dependency in ``fas.toml``
``fas web``             serve the website, downloads and browser playground
``fas version``         print version information

Exit codes: 0 success, 1 compile/runtime/lint failure, 2 usage error.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from . import __version__
from .diagnostics import print_diagnostics
from .pipeline import compile_source, resolve_module, run_source


USAGE = """\
FAS+ — a modern, statically typed language

Usage: fas <command> [arguments]

Commands:
  run <file>          Compile and run a FAS+ program
  check <file>        Compile without running; report diagnostics only
  build <file>        Emit a .fasc bytecode file
  disasm <file>       Print bytecode disassembly (.fas or .fasc)
  fmt <file>...       Format FAS+ source files (--check to verify only)
  lint <file>...      Report static-analysis warnings
  test [dir]          Run every `test` block in the directory
  doc <dir>           Generate HTML documentation into docs/api
  new <name>          Create a new project directory
  add <package>       Add a dependency to fas.toml
  web [--port N]      Serve the FAS+ website, downloads and playground
  web --build DIR     Write a static copy of the site (no live playground)
  web --public URL    Origin used in the install one-liner, e.g. https://fas.plus
  upgrade             Re-run the installer to update FAS+ in place
  doctor              Check the installation and report what is missing
  version             Show the FAS+ version

Options:
  -h, --help          Show this help
  -v, --version       Show the FAS+ version
"""


def _fail(message: str) -> int:
    print(f"fas: {message}", file=sys.stderr)
    return 2


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"fas: cannot read `{path}`: {exc.strerror or exc}", file=sys.stderr)
        return None


def cmd_run(path: str, program_args: list[str]) -> int:
    text = _read(path)
    if text is None:
        return 2
    # Everything after `--` belongs to the program, not to `fas`.
    if "--" in program_args:
        program_args = program_args[program_args.index("--") + 1 :]
    out = io.StringIO()
    err = io.StringIO()
    code, result = run_source(text, name=Path(path).stem, stdout=out, stderr=err, args=program_args)
    sys.stdout.write(out.getvalue())
    if code != 0:
        sys.stderr.write(err.getvalue())
        if not result.ok:
            print_diagnostics(result.diagnostics, result.sources, stream=sys.stderr)
        return 1
    return 0


def cmd_check(path: str) -> int:
    text = _read(path)
    if text is None:
        return 2
    result = compile_source(text, name=Path(path).stem, path=path)
    if not result.diagnostics.items:
        print(f"{path}: ok")
        return 0
    print_diagnostics(result.diagnostics, result.sources)
    return 0 if result.ok else 1


def cmd_build(path: str) -> int:
    text = _read(path)
    if text is None:
        return 2
    result = compile_source(text, name=Path(path).stem, path=path)
    if not result.ok:
        print_diagnostics(result.diagnostics, result.sources)
        return 1
    target = Path(path).with_suffix(".fasc")
    from .serialize import write_module

    target.write_bytes(write_module(result.bytecode))
    print(f"built {target} ({target.stat().st_size} bytes)")
    return 0


def _load_bytecode(path: str):
    """Compile a source file, or read a `.fasc` file produced by `fas build`."""
    if Path(path).suffix == ".fasc":
        from .serialize import BytecodeFormatError, read_module

        try:
            return read_module(Path(path).read_bytes()), None
        except (OSError, BytecodeFormatError) as exc:
            print(f"fas: cannot read `{path}`: {exc}", file=sys.stderr)
            return None, 2
    text = _read(path)
    if text is None:
        return None, 2
    result = compile_source(text, name=Path(path).stem, path=path)
    if not result.ok:
        print_diagnostics(result.diagnostics, result.sources)
        return None, 1
    return result.bytecode, None


def cmd_disasm(path: str, as_json: bool) -> int:
    module, code = _load_bytecode(path)
    if module is None:
        return code or 1
    if as_json:
        payload = {
            "entry": module.entry,
            "globals": module.global_names,
            "functions": [
                {
                    "index": fn.index,
                    "name": fn.name,
                    "arity": fn.arity,
                    "locals": fn.nlocals,
                    "disassembly": module.disassemble(fn.index),
                }
                for fn in module.functions
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0
    sys.stdout.write(module.disassemble())
    return 0


def cmd_fmt(paths: list[str], check_only: bool) -> int:
    from .format import format_source

    status = 0
    for path in paths:
        text = _read(path)
        if text is None:
            return 2
        formatted = format_source(text)
        if check_only:
            if formatted != text:
                print(f"{path}: needs formatting")
                status = 1
            continue
        if formatted != text:
            Path(path).write_text(formatted, encoding="utf-8")
            print(f"formatted {path}")
    return status


def cmd_lint(paths: list[str]) -> int:
    from .lint import lint_source

    total = 0
    for path in paths:
        text = _read(path)
        if text is None:
            return 2
        issues = lint_source(text, name=Path(path).stem)
        for issue in issues:
            print(f"{path}:{issue.line}:{issue.column}: {issue.severity}[{issue.code}]: {issue.message}")
            if issue.help:
                print(f"  help: {issue.help}")
        total += sum(1 for i in issues if i.severity == "error")
    return 1 if total else 0


def cmd_test(directory: str | None) -> int:
    from .testing import run_tests

    root = Path(directory or "tests")
    if not root.exists():
        print(f"fas: no test directory at `{root}`", file=sys.stderr)
        return 2
    report = run_tests(root)
    for case in report.cases:
        mark = "ok  " if case.passed else "FAIL"
        print(f"{mark} {case.name}" + (f" — {case.message}" if case.message else ""))
    print(f"\n{report.passed} passed, {report.failed} failed, {report.total} total")
    return 0 if report.failed == 0 else 1


def cmd_doc(directory: str | None) -> int:
    from .docs import generate_docs

    root = Path(directory or ".")
    written = generate_docs(root)
    if not written:
        print("fas: no source files with documentation found", file=sys.stderr)
        return 1
    for page in written:
        print(f"wrote {page}")
    return 0


def cmd_new(name: str) -> int:
    target = Path(name)
    if target.exists():
        return _fail(f"`{target}` already exists")
    (target / "src").mkdir(parents=True)
    (target / "fas.toml").write_text(
        f'[package]\nname = "{target.name}"\nversion = "0.1.0"\nentry = "src/main.fas"\n\n[dependencies]\n',
        encoding="utf-8",
    )
    (target / "src" / "main.fas").write_text(
        'function main() {\n    print("Hello from FAS+")\n}\n', encoding="utf-8"
    )
    print(f"created project `{target.name}`")
    print(f"  cd {target.name} && fas run src/main.fas")
    return 0


def cmd_upgrade(base: str = "") -> int:
    """Re-runs the site installer, which replaces ~/.fasplus in place."""
    import os
    import subprocess
    import tempfile
    import urllib.request

    base = (base or os.environ.get("FAS_BASE") or "").rstrip("/")
    if not base:
        home = Path(os.environ.get("FAS_HOME", Path.home() / ".fasplus"))
        marker = home / "install-source"
        if marker.is_file():
            base = marker.read_text(encoding="utf-8").strip().rstrip("/")
    if not base:
        return _fail(
            "no install source recorded — pass the site URL, e.g. `fas upgrade https://fas.plus`"
        )
    url = f"{base}/install.sh"
    print(f"upgrading FAS+ from {base}")
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            script = response.read()
    except Exception as exc:  # noqa: BLE001 - report any network failure plainly
        return _fail(f"could not fetch {url}: {exc}")
    with tempfile.NamedTemporaryFile("wb", suffix=".sh", delete=False) as handle:
        handle.write(script)
        path = Path(handle.name)
    try:
        result = subprocess.run(["sh", str(path)], env={**os.environ, "FAS_BASE": base})
    finally:
        path.unlink(missing_ok=True)
    return result.returncode


def cmd_doctor() -> int:
    """Prints a short health report for the installation."""
    import os
    import shutil
    import sysconfig

    ok = True
    print(f"FAS+ {__version__}")
    print(f"  python        {sys.version.split()[0]} ({sysconfig.get_platform()})")
    if sys.version_info < (3, 11):
        print("  ! python 3.11 or newer is required")
        ok = False

    home = Path(os.environ.get("FAS_HOME", Path.home() / ".fasplus"))
    print(f"  install       {home} {'(found)' if home.exists() else '(not installed — running from a checkout)'}")

    on_path = shutil.which("fas")
    print(f"  fas on PATH   {on_path or 'not found — add ' + str(Path.home() / '.local/bin') + ' to PATH'}")

    stdlib = Path(__file__).resolve().parent.parent / "stdlib"
    modules = sorted(p.stem for p in stdlib.glob("std/*.fas")) if stdlib.exists() else []
    listing = ", ".join(modules[:4]) + (", …" if len(modules) > 4 else "")
    print(f"  stdlib        {len(modules)} modules ({listing})")

    from . import web as web_module

    bundle = web_module.install_bundle()
    print(f"  packages      tarball {len(bundle['tarball']) / 1024:.0f} KiB, sha256 {bundle['sha256'][:16]}…")
    print()
    print("ok" if ok else "problems found")
    return 0 if ok else 1


def cmd_add(package: str) -> int:
    manifest = Path("fas.toml")
    if not manifest.exists():
        return _fail("no fas.toml here — run `fas new NAME` first")
    text = manifest.read_text(encoding="utf-8")
    name, _, version = package.partition("@")
    if not name:
        return _fail("expected a package name, for example `fas add json@1.2.0`")
    version = version or "1.0.0"
    if "[dependencies]" in text:
        if any(line.strip().startswith(name + " ") or line.strip().startswith(name + "=")
               for line in text.splitlines()):
            print(f"`{name}` is already a dependency")
            return 0
        text = text.replace("[dependencies]", f'[dependencies]\n{name} = "{version}"', 1)
    else:
        text += f'\n[dependencies]\n{name} = "{version}"\n'
    manifest.write_text(text, encoding="utf-8")
    print(f"added {name} = \"{version}\" to fas.toml")
    print("note: the package registry is not implemented yet; vendored modules are resolved locally.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    command, rest = argv[0], argv[1:]
    try:
        if command in ("-v", "--version", "version"):
            print(f"FAS+ {__version__}")
            return 0
        if command == "run":
            if not rest:
                return _fail("`fas run` needs a file")
            return cmd_run(rest[0], rest[1:])
        if command == "check":
            if not rest:
                return _fail("`fas check` needs a file")
            return cmd_check(rest[0])
        if command == "build":
            if not rest:
                return _fail("`fas build` needs a file")
            return cmd_build(rest[0])
        if command == "disasm":
            files = [a for a in rest if not a.startswith("--")]
            if not files:
                return _fail("`fas disasm` needs a file")
            return cmd_disasm(files[0], "--json" in rest)
        if command == "fmt":
            files = [a for a in rest if not a.startswith("--")]
            if not files:
                return _fail("`fas fmt` needs at least one file")
            return cmd_fmt(files, "--check" in rest)
        if command == "lint":
            files = [a for a in rest if not a.startswith("--")]
            if not files:
                return _fail("`fas lint` needs at least one file")
            return cmd_lint(files)
        if command == "test":
            return cmd_test(rest[0] if rest else None)
        if command == "doc":
            return cmd_doc(rest[0] if rest else None)
        if command == "new":
            if not rest:
                return _fail("`fas new` needs a project name")
            return cmd_new(rest[0])
        if command == "web":
            from .web import build_site, serve

            host = "0.0.0.0"
            port = 8000
            public_url = ""
            build_dir = None
            rest_args = list(rest)
            while rest_args:
                arg = rest_args.pop(0)
                if arg in ("--port", "-p") and rest_args:
                    try:
                        port = int(rest_args.pop(0))
                    except ValueError:
                        return _fail("`--port` needs a number")
                elif arg.startswith("--port="):
                    try:
                        port = int(arg.split("=", 1)[1])
                    except ValueError:
                        return _fail("`--port` needs a number")
                elif arg in ("--host", "-H") and rest_args:
                    host = rest_args.pop(0)
                elif arg.startswith("--host="):
                    host = arg.split("=", 1)[1]
                elif arg in ("--public", "-u") and rest_args:
                    public_url = rest_args.pop(0)
                elif arg.startswith("--public="):
                    public_url = arg.split("=", 1)[1]
                elif arg in ("--build", "--static") and rest_args:
                    build_dir = Path(rest_args.pop(0))
                elif arg.startswith("--build=") or arg.startswith("--static="):
                    build_dir = Path(arg.split("=", 1)[1])
                else:
                    return _fail(f"unknown option for `web`: {arg}")
            if build_dir is not None:
                return build_site(build_dir, public_url)
            return serve(host, port, public_url)
        if command == "add":
            if not rest:
                return _fail("`fas add` needs a package name")
            return cmd_add(rest[0])
        if command == "upgrade":
            return cmd_upgrade(rest[0] if rest else "")
        if command == "doctor":
            return cmd_doctor()
        print(f"fas: unknown command `{command}`\n", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
