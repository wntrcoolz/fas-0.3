"""`fas web` — the FAS+ website, download server and browser playground.

One process serves three things:

* the landing page with guides and download links,
* a downloadable archive of the toolchain (`/download/fasplus-0.3.0.zip`),
* a JSON API that compiles and runs FAS+ source in the browser editor.

It uses only the Python standard library, so it works anywhere the compiler
works. Bind it to ``0.0.0.0`` and it is reachable from other machines.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import signal
import sys
import threading
import time
import zipfile
from pathlib import Path

from .diagnostics import print_diagnostics
from .format import format_source
from .pipeline import compile_source
from .vm import VM, VMError

ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = ROOT / "web"
VERSION = "0.3.0"
ARCHIVE_NAME = f"fasplus-{VERSION}.zip"

#: Instructions a playground program may execute before it is stopped.
STEP_BUDGET = 800_000
#: Wall-clock seconds a playground program may run.
TIME_LIMIT = 5.0
#: Largest request body accepted by the API, in bytes.
MAX_BODY = 256 * 1024

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".md": "text/markdown; charset=utf-8",
    ".fas": "text/plain; charset=utf-8",
    ".zip": "application/zip",
    ".sh": "text/plain; charset=utf-8",
}


# --------------------------------------------------------------------------
# Downloadable artifacts
# --------------------------------------------------------------------------
def _archive_members() -> list[Path]:
    """Files that make up a usable FAS+ installation."""
    members: list[Path] = []
    for name in ("bin", "fasplus", "stdlib", "examples", "tests", "web", "docs"):
        base = ROOT / name
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in (".pyc", ".fasc"):
                continue
            members.append(path)
    for name in ("README.md", "LICENSE", ".gitignore"):
        path = ROOT / name
        if path.is_file():
            members.append(path)
    return members


def build_archive() -> bytes:
    """Zips the toolchain in memory so downloads never touch the disk."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in _archive_members():
            archive.write(path, f"fasplus-{VERSION}/{path.relative_to(ROOT).as_posix()}")
        archive.writestr(
            f"fasplus-{VERSION}/INSTALL.md",
            (
                "# Installing FAS+\n\n"
                "Requirements: Python 3.11 or newer. Nothing else.\n\n"
                "```bash\n"
                f"unzip {ARCHIVE_NAME}\n"
                f"cd fasplus-{VERSION}\n"
                "./bin/fas version\n"
                "./bin/fas run examples/hello.fas\n"
                "```\n\n"
                "Put it on your PATH so `fas` works from any directory:\n\n"
                "```bash\n"
                f'echo "export PATH=\\"$PWD/bin:$PATH\\"" >> ~/.bashrc\n'
                "```\n\n"
                "Then, in any terminal — VS Code's integrated terminal included:\n\n"
                "```bash\n"
                "fas new myproject\n"
                "cd myproject\n"
                "fas run src/main.fas\n"
                "```\n\n"
                "Start the website and playground with `fas web`.\n"
            ),
        )
    return buffer.getvalue()


INSTALL_SCRIPT = """#!/usr/bin/env sh
# Install FAS+ {version} into ~/.fasplus and put `fas` on your PATH.
set -eu

DEST="${{HOME}}/.fasplus"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "Downloading FAS+ {version}..."
if command -v curl >/dev/null 2>&1; then
    curl -fsSL "{base}/download/{archive}" -o "$TMP/fasplus.zip"
else
    wget -q "{base}/download/{archive}" -O "$TMP/fasplus.zip"
fi

unzip -q "$TMP/fasplus.zip" -d "$TMP"
rm -rf "$DEST"
mv "$TMP/fasplus-{version}" "$DEST"
chmod +x "$DEST/bin/fas"

echo "Installed to $DEST"
echo
echo "Add this to your shell profile (~/.bashrc or ~/.zshrc):"
echo "  export PATH=\\"$DEST/bin:$PATH\\""
echo
echo "Then run: fas version"
"""


# --------------------------------------------------------------------------
# A deliberately small Markdown renderer
# --------------------------------------------------------------------------
_INLINE_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _inline(text: str) -> str:
    out = _escape(text)
    out = _INLINE_CODE.sub(lambda m: f"<code>{m.group(1)}</code>", out)
    out = _BOLD.sub(lambda m: f"<strong>{m.group(1)}</strong>", out)
    out = _LINK.sub(
        lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>',
        out,
    )
    return out


def render_markdown(text: str) -> str:
    """Converts the subset of Markdown used by the docs into HTML.

    The repository's documentation is the source of truth, so the website
    renders those same files instead of keeping a second copy of the prose.
    """
    lines = text.splitlines()
    html: list[str] = []
    paragraph: list[str] = []
    list_kind: str | None = None
    in_code = False
    code: list[str] = []
    language = ""

    def flush_paragraph() -> None:
        if paragraph:
            html.append("<p>" + _inline(" ".join(paragraph)) + "</p>")
            paragraph.clear()

    def close_list() -> None:
        nonlocal list_kind
        if list_kind is not None:
            html.append(f"</{list_kind}>")
            list_kind = None

    for line in lines:
        stripped = line.strip()
        if in_code:
            if stripped.startswith("```"):
                label = f' data-lang="{_escape(language)}"' if language else ""
                body = _escape("\n".join(code))
                html.append(f"<pre{label}><code>{body}</code></pre>")
                in_code = False
                code.clear()
                language = ""
            else:
                code.append(line)
            continue
        if stripped.startswith("```"):
            flush_paragraph()
            close_list()
            in_code = True
            language = stripped[3:].strip()
            continue
        if not stripped:
            flush_paragraph()
            close_list()
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_paragraph()
            close_list()
            level = len(heading.group(1))
            anchor = re.sub(r"[^a-z0-9]+", "-", heading.group(2).lower()).strip("-")
            html.append(
                f'<h{level} id="{anchor}">{_inline(heading.group(2))}</h{level}>'
            )
            continue
        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        ordered = re.match(r"^\d+\.\s+(.*)$", stripped)
        if bullet or ordered:
            flush_paragraph()
            wanted = "ul" if bullet else "ol"
            if list_kind != wanted:
                close_list()
                html.append(f"<{wanted}>")
                list_kind = wanted
            html.append(f"<li>{_inline((bullet or ordered).group(1))}</li>")
            continue
        if stripped.startswith(">"):
            flush_paragraph()
            close_list()
            html.append(f"<blockquote>{_inline(stripped[1:].strip())}</blockquote>")
            continue
        if stripped.startswith("---"):
            flush_paragraph()
            close_list()
            html.append("<hr>")
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            flush_paragraph()
            close_list()
            html.append(f'<p class="table-row">{_inline(stripped)}</p>')
            continue
        paragraph.append(stripped)

    if in_code:
        html.append("<pre><code>" + _escape("\n".join(code)) + "</code></pre>")
    flush_paragraph()
    close_list()
    return "\n".join(html)


# --------------------------------------------------------------------------
# Running user code
# --------------------------------------------------------------------------
class _Timeout(Exception):
    pass


def run_playground(source: str, args: list[str] | None = None) -> dict:
    """Compiles and runs `source`, returning everything the page needs."""
    started = time.perf_counter()
    result = compile_source(source, name="playground")
    if not result.ok:
        diagnostics = io.StringIO()
        print_diagnostics(result.diagnostics, result.sources, stream=diagnostics)
        return {
            "ok": False,
            "phase": "compile",
            "stdout": "",
            "stderr": diagnostics.getvalue(),
            "ms": round((time.perf_counter() - started) * 1000, 1),
        }

    out, err = io.StringIO(), io.StringIO()
    machine = VM(result.bytecode, stdout=out, stderr=err, args=args or [])
    machine.step_budget = STEP_BUDGET
    failure: str | None = None

    def _alarm(signum, frame):  # pragma: no cover - signal driven
        raise _Timeout()

    use_alarm = hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()
    if use_alarm:
        previous = signal.signal(signal.SIGALRM, _alarm)
        signal.setitimer(signal.ITIMER_REAL, TIME_LIMIT)
    try:
        machine.run(quiet=True)
    except VMError as exc:
        failure = f"runtime error[{exc.code}]: {exc.message}"
        if exc.hint:
            failure += f"\n help: {exc.hint}"
    except SystemExit as exc:
        if exc.code not in (0, None):
            failure = f"exited with status {exc.code}"
    except _Timeout:
        failure = f"timeout: the program ran longer than {TIME_LIMIT:.0f}s"
    except RecursionError:
        failure = "runtime error[R0003]: stack overflow"
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    return {
        "ok": failure is None,
        "phase": "run" if failure is None else "runtime",
        "stdout": out.getvalue(),
        "stderr": (err.getvalue() + (failure or "")),
        "ms": round((time.perf_counter() - started) * 1000, 1),
        "steps": machine.steps,
    }


def run_format(source: str) -> dict:
    try:
        return {"ok": True, "source": format_source(source)}
    except Exception as exc:  # noqa: BLE001 - the formatter is best effort
        return {"ok": False, "error": str(exc)}


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
def _make_handler(archive: bytes, docs: dict[str, str]):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        server_version = f"fas-web/{VERSION}"
        protocol_version = "HTTP/1.1"

        # -- helpers -------------------------------------------------
        def _send(self, status: int, body: bytes, content_type: str, headers=None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, payload: dict, status: int = 200) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), MIME[".json"])

        def _error(self, status: int, message: str) -> None:
            self._json({"ok": False, "error": message}, status)

        def _body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY:
                raise ValueError("request body is too large")
            return self.rfile.read(length) if length else b""

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            sys.stderr.write("[web] " + (format % args) + "\n")

        # -- routing -------------------------------------------------
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path == "/api/examples":
                return self._json({"ok": True, "examples": _examples()})
            if path == f"/download/{ARCHIVE_NAME}":
                return self._send(
                    200,
                    archive,
                    MIME[".zip"],
                    {"Content-Disposition": f'attachment; filename="{ARCHIVE_NAME}"'},
                )
            if path == "/install.sh":
                base = f"http://{self.headers.get('Host', 'localhost:8000')}"
                script = INSTALL_SCRIPT.format(version=VERSION, base=base, archive=ARCHIVE_NAME)
                return self._send(200, script.encode("utf-8"), MIME[".sh"])
            if path.startswith("/docs/"):
                return self._doc(path[len("/docs/") :])
            if path.startswith("/files/"):
                # Source files shown in the playground's example list.
                return self._example_file(path[len("/files/") :])
            return self._static(path.lstrip("/"))

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            try:
                raw = self._body()
            except ValueError as exc:
                return self._error(413, str(exc))
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._error(400, "expected a JSON object")
            source = payload.get("source", "")
            if not isinstance(source, str):
                return self._error(400, "`source` must be a string")
            if path == "/api/run":
                args = payload.get("args") or []
                if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                    return self._error(400, "`args` must be a list of strings")
                return self._json(run_playground(source, args))
            if path == "/api/format":
                return self._json(run_format(source))
            return self._error(404, f"no such endpoint: {path}")

        # -- file serving --------------------------------------------
        def _static(self, relative: str) -> None:
            candidate = (WEB_ROOT / relative).resolve()
            if not str(candidate).startswith(str(WEB_ROOT.resolve())):
                return self._error(403, "outside the web root")
            if not candidate.is_file():
                return self._error(404, "not found")
            self._send(200, candidate.read_bytes(), MIME.get(candidate.suffix, "application/octet-stream"))

        def _doc(self, relative: str) -> None:
            name = docs.get(relative)
            if name is None:
                return self._error(404, "no such document")
            text = (ROOT / name).read_text(encoding="utf-8")
            body = (
                "<!doctype html><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>FAS+ — " + relative + "</title>"
                "<link rel='stylesheet' href='/style.css'>"
                "<article class='doc'>" + render_markdown(text) + "</article>"
                "<p class='back'><a href='/'>&larr; back to the site</a></p>"
            )
            self._send(200, body.encode("utf-8"), MIME[".html"])

        def _example_file(self, relative: str) -> None:
            candidate = (ROOT / "examples" / relative).resolve()
            if not str(candidate).startswith(str((ROOT / "examples").resolve())):
                return self._error(403, "outside the examples directory")
            if not candidate.is_file():
                return self._error(404, "not found")
            self._send(200, candidate.read_bytes(), "text/plain; charset=utf-8")

    return Handler, ThreadingHTTPServer


DOCS = {
    "language": "docs/specification/language.md",
    "architecture": "docs/architecture/implementation.md",
    "stdlib": "docs/reference/stdlib.md",
    "tour": "docs/tutorials/tour.md",
    "readme": "README.md",
}


def _examples() -> list[dict]:
    entries = []
    for path in sorted((ROOT / "examples").glob("*.fas")):
        first = ""
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("///"):
                first = stripped[3:].strip()
                if first:
                    break
        entries.append({"name": path.name, "title": first or path.stem, "url": f"/files/{path.name}"})
    return entries


def serve(host: str = "0.0.0.0", port: int = 8000) -> int:
    archive = build_archive()
    Handler, server_class = _make_handler(archive, DOCS)
    try:
        server = server_class((host, port), Handler)
    except OSError as exc:
        print(f"fas: cannot listen on {host}:{port}: {exc}", file=sys.stderr)
        return 1
    size = len(archive) / 1024
    print(f"FAS+ {VERSION} web — serving on http://{host}:{port}")
    print(f"  landing page  http://localhost:{port}/")
    print(f"  playground    http://localhost:{port}/#playground")
    print(f"  download      http://localhost:{port}/download/{ARCHIVE_NAME} ({size:.0f} KiB)")
    print("  press Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


def build_site(output: Path) -> int:
    """Writes a static copy of the site (no playground execution) to `output`."""
    if output.exists():
        shutil.rmtree(output)
    shutil.copytree(WEB_ROOT, output)
    (output / "download").mkdir(exist_ok=True)
    (output / "download" / ARCHIVE_NAME).write_bytes(build_archive())
    (output / "install.sh").write_text(
        INSTALL_SCRIPT.format(version=VERSION, base="", archive=ARCHIVE_NAME),
        encoding="utf-8",
    )
    for slug, name in DOCS.items():
        text = (ROOT / name).read_text(encoding="utf-8")
        page = (
            "<!doctype html><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>FAS+ — {slug}</title><link rel='stylesheet' href='/style.css'>"
            "<article class='doc'>" + render_markdown(text) + "</article>"
            "<p class='back'><a href='/'>&larr; back to the site</a></p>"
        )
        (output / f"{slug}.html").write_text(page, encoding="utf-8")
    print(f"wrote {output} (open {output / 'index.html'})")
    return 0
