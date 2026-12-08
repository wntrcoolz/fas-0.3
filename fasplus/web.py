"""`fas web` — the FAS+ website, download server and browser playground.

One process serves three things:

* the landing page with guides and download links,
* a downloadable archive of the toolchain (`/download/fasplus-0.3.0.zip`),
* a JSON API that compiles and runs FAS+ source in the browser editor.

It uses only the Python standard library, so it works anywhere the compiler
works. Bind it to ``0.0.0.0`` and it is reachable from other machines.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import signal
import sys
import threading
import tarfile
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
TARBALL_NAME = f"fasplus-{VERSION}.tar.gz"
PACKAGE_DIR = f"fasplus-{VERSION}"
#: Fixed timestamp for packed files: reproducible output, and zip cannot store 1970.
SOURCE_DATE_EPOCH = 946684800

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
    ".tar.gz": "application/gzip",
    ".txt": "text/plain; charset=utf-8",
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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def install_bundle(base_url: str = "") -> dict:
    """Everything the install routes serve, built once and cached in memory."""
    tarball = build_tarball(base_url)
    archive = build_archive()
    return {"tarball": tarball, "archive": archive, "sha256": _sha256(tarball)}


def _install_notes(base: str) -> str:
    """INSTALL.md written inside both archives."""
    prefix = f"{base}/" if base else ""
    return (
        "# Installing FAS+\n\n"
        "Requirements: Python 3.11 or newer, and `tar` (already on macOS and Linux).\n\n"
        "## One line, from a terminal\n\n"
        "```bash\n"
        f"curl -fsSL {prefix}install.sh | sh\n"
        "```\n\n"
        "That installs the toolchain to `~/.fasplus`, links `fas` into\n"
        "`~/.local/bin`, and prints the one `export PATH=...` line to add if the\n"
        "`fas` command is not found. VS Code's integrated terminal works fine.\n\n"
        "## From this directory\n\n"
        "```bash\n"
        "./bin/fas version\n"
        "./bin/fas run examples/hello.fas\n"
        "./bin/fas test tests/\n"
        "```\n\n"
        "## Your first project\n\n"
        "```bash\n"
        "fas new myproject\n"
        "cd myproject\n"
        "fas run src/main.fas\n"
        "```\n\n"
        "Start the website and playground with `fas web`.\n"
    )


def build_archive() -> bytes:
    """Zips the toolchain in memory so downloads never touch the disk."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in _archive_members():
            archive.write(path, f"{PACKAGE_DIR}/{path.relative_to(ROOT).as_posix()}")
        archive.writestr(f"{PACKAGE_DIR}/INSTALL.md", _install_notes(""))
    return buffer.getvalue()


def build_tarball(base_url: str = "") -> bytes:
    """Packs the toolchain as a .tar.gz that `install.sh` unpacks.

    A tarball (rather than a zip) means the installer needs nothing but `tar`,
    which every macOS and Linux box already has. File modes are preserved, so
    ``bin/fas`` arrives executable.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in _archive_members():
            info = archive.gettarinfo(str(path), arcname=f"{PACKAGE_DIR}/{path.relative_to(ROOT).as_posix()}")
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = SOURCE_DATE_EPOCH
            with path.open("rb") as handle:
                archive.addfile(info, handle)
        notes = _install_notes(base_url).encode("utf-8")
        info = tarfile.TarInfo(f"{PACKAGE_DIR}/INSTALL.md")
        info.size = len(notes)
        info.mode = 0o644
        info.mtime = SOURCE_DATE_EPOCH
        archive.addfile(info, io.BytesIO(notes))
    return buffer.getvalue()


INSTALL_SCRIPT = r"""#!/bin/sh
# FAS+ __VERSION__ installer.
#
#   curl -fsSL __BASE__/install.sh | sh
#
# Installs the toolchain into ~/.fasplus, links `fas` into ~/.local/bin,
# and prints the PATH line to add if `fas` is not found. Re-running upgrades.
set -eu

BASE="${FAS_BASE:-__BASE__}"
DEST="${FAS_HOME:-$HOME/.fasplus}"
BIN_DIR="$HOME/.local/bin"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/fasplus.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT HUP INT TERM

say() { printf '%s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || fail "python3 is required (3.11 or newer). Install Python, then run this again."
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    fail "FAS+ needs Python 3.11 or newer; this is $(python3 -V 2>&1)."
fi
command -v tar >/dev/null 2>&1 || fail "tar is required to unpack FAS+."

say "FAS+ __VERSION__  ·  installing into $DEST"

URL="$BASE/download/__TARBALL__"
if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$URL" -o "$TMP/fasplus.tar.gz" || fail "could not download $URL"
elif command -v wget >/dev/null 2>&1; then
    wget -q "$URL" -O "$TMP/fasplus.tar.gz" || fail "could not download $URL"
else
    fail "need curl or wget to download FAS+"
fi

if command -v sha256sum >/dev/null 2>&1; then
    HAVE="$(sha256sum "$TMP/fasplus.tar.gz" | cut -d' ' -f1)"
elif command -v shasum >/dev/null 2>&1; then
    HAVE="$(shasum -a 256 "$TMP/fasplus.tar.gz" | cut -d' ' -f1)"
else
    HAVE=""
fi
if [ -n "$HAVE" ]; then
    [ "$HAVE" = "__SHA256__" ] || fail "checksum mismatch: expected __SHA256__, got $HAVE"
    say "checksum  ok (sha256 $HAVE)"
fi

tar -xzf "$TMP/fasplus.tar.gz" -C "$TMP" || fail "the download was not a valid archive"
test -f "$TMP/__PACKAGE__/bin/fas" || fail "the archive did not contain bin/fas"

rm -rf "$DEST"
mv "$TMP/__PACKAGE__" "$DEST"
chmod +x "$DEST/bin/fas"
mkdir -p "$BIN_DIR"
ln -sf "$DEST/bin/fas" "$BIN_DIR/fas"

say ""
say "Installed FAS+ to $DEST"
say "Linked   $BIN_DIR/fas"
if command -v fas >/dev/null 2>&1; then
    say ""
    say "Try it:"
    say "  fas version"
    say "  fas new hello && cd hello && fas run src/main.fas"
else
    say ""
    say "Add FAS+ to your PATH (once), then open a new terminal:"
    say "  echo 'export PATH=\"$BIN_DIR:\$PATH\"' >> ~/.profile"
    say ""
    say "Or run it directly right now:"
    say "  $BIN_DIR/fas version"
fi
printf '%s\n' "$BASE" > "$DEST/install-source"

say ""
say "Docs: $BASE/docs/tour   ·   Playground: $BASE/#playground"
"""


INSTALL_PS1 = r"""# FAS+ __VERSION__ installer for Windows PowerShell.
#
#   irm __BASE__/install.ps1 | iex
#
# Unpacks the toolchain into $env:USERPROFILE\.fasplus and puts a `fas.cmd`
# shim on the user PATH. Re-running upgrades. Requires Python 3.11+.
$ErrorActionPreference = "Stop"
$base = if ($env:FAS_BASE) { $env:FAS_BASE } else { "__BASE__" }
$dest = if ($env:FAS_HOME) { $env:FAS_HOME } else { Join-Path $env:USERPROFILE ".fasplus" }
$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("fasplus-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null

function Fail($message) {
    Write-Host "error: $message" -ForegroundColor Red
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    exit 1
}

try {
    python --version *> $null
    if ($LASTEXITCODE -ne 0) { Fail "python is required (3.11 or newer). Install it from python.org, then run this again." }
} catch { Fail "python is required (3.11 or newer)." }
$minor = & python -c "import sys; print(0 if sys.version_info >= (3, 11) else 1)"
if ($minor.Trim() -ne "0") { Fail "FAS+ needs Python 3.11 or newer." }

Write-Host "FAS+ __VERSION__  -  installing into $dest"

$url = "$base/download/__TARBALL__"
$tgz = Join-Path $tmp "fasplus.tar.gz"
Write-Host "Downloading $url"
Invoke-WebRequest -Uri $url -OutFile $tgz -UseBasicParsing

$hash = (Get-FileHash -Algorithm SHA256 -Path $tgz).Hash.ToLower()
if ($hash -ne "__SHA256__") { Fail "checksum mismatch: expected __SHA256__, got $hash" }
Write-Host "checksum  ok (sha256 $hash)"

tar -xzf $tgz -C $tmp
if ($LASTEXITCODE -ne 0) { Fail "could not unpack the archive" }
$pkg = Join-Path $tmp "__PACKAGE__"
if (-not (Test-Path (Join-Path $pkg "bin\fas"))) { Fail "the archive did not contain bin\fas" }

if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
Move-Item -Path $pkg -Destination $dest

$shimDir = Join-Path $env:USERPROFILE ".fasplus\bin"
New-Item -ItemType Directory -Path $shimDir -Force | Out-Null
$shim = Join-Path $shimDir "fas.cmd"
"@echo off`r`npython `"$dest\bin\fas`" %*" | Set-Content -Path $shim -Encoding ASCII

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -notlike "*$shimDir*") {
    [Environment]::SetEnvironmentVariable("Path", "$userPath;$shimDir", "User")
    Write-Host ""
    Write-Host "Added $shimDir to your user PATH. Open a new terminal to use it."
}

Write-Host ""
Write-Host "Installed FAS+ to $dest"
Write-Host "Shim     $shim"
Write-Host ""
Write-Host "Try it:"
Write-Host "  fas version"
Write-Host "  fas new hello; cd hello; fas run src/main.fas"
Write-Host ""
Write-Host "Docs: $base/docs/tour"
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
"""


def install_script(base: str, sha256: str = "") -> str:
    """Renders install.sh with absolute URLs for the host it was requested from."""
    base = base.rstrip("/")
    return (
        INSTALL_SCRIPT.replace("__VERSION__", VERSION)
        .replace("__BASE__", base)
        .replace("__PACKAGE__", PACKAGE_DIR)
        .replace("__TARBALL__", TARBALL_NAME)
        .replace("__SHA256__", sha256 or "0" * 64)
    )


def install_ps1(base: str, sha256: str = "") -> str:
    """Renders the PowerShell installer for the same archive."""
    base = base.rstrip("/")
    return (
        INSTALL_PS1.replace("__VERSION__", VERSION)
        .replace("__BASE__", base)
        .replace("__PACKAGE__", PACKAGE_DIR)
        .replace("__TARBALL__", TARBALL_NAME)
        .replace("__SHA256__", sha256 or "0" * 64)
    )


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
    Supports headings, paragraphs, fenced code, lists (with hanging
    continuation lines), blockquotes, rules and pipe tables.
    """
    lines = text.splitlines()
    html: list[str] = []
    paragraph: list[str] = []
    list_kind: str | None = None
    blockquote: list[str] = []
    table: list[list[str]] = []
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

    def close_blockquote() -> None:
        if blockquote:
            body = "<br>".join(_inline(part) for part in blockquote)
            html.append(f"<blockquote><p>{body}</p></blockquote>")
            blockquote.clear()

    def close_table() -> None:
        if not table:
            return

        def cells(tag: str, row: list[str]) -> str:
            return "".join(f"<{tag}>{_inline(cell)}</{tag}>" for cell in row)

        header, *body = table
        html.append("<table><thead><tr>" + cells("th", header) + "</tr></thead><tbody>")
        for row in body:
            html.append("<tr>" + cells("td", row) + "</tr>")
        html.append("</tbody></table>")
        table.clear()

    def flush_block() -> None:
        close_table()
        flush_paragraph()
        close_blockquote()
        close_list()

    def cells_of(line: str) -> list[str]:
        return [cell.strip() for cell in line.strip().strip("|").split("|")]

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
            flush_block()
            in_code = True
            language = stripped[3:].strip()
            continue

        if not stripped:
            flush_block()
            continue

        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_block()
            level = len(heading.group(1))
            anchor = re.sub(r"[^a-z0-9]+", "-", heading.group(2).lower()).strip("-")
            html.append(f'<h{level} id="{anchor}">{_inline(heading.group(2))}</h{level}>')
            continue

        if stripped.startswith("|") and stripped.endswith("|"):
            flush_paragraph()
            close_blockquote()
            close_list()
            row = cells_of(stripped)
            if all(re.fullmatch(r":?-{2,}:?", cell) for cell in row if cell):
                continue  # the | --- | separator row
            table.append(row)
            continue

        if stripped.startswith(">"):
            flush_paragraph()
            close_table()
            close_list()
            blockquote.append(stripped[1:].strip())
            continue

        if stripped.startswith("---") or stripped.startswith("***"):
            flush_block()
            html.append("<hr>")
            continue

        bullet = re.match(r"^[-*+]\s+(.*)$", stripped)
        ordered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if bullet or ordered:
            flush_paragraph()
            close_table()
            close_blockquote()
            wanted = "ul" if bullet else "ol"
            if list_kind != wanted:
                close_list()
                html.append(f"<{wanted}>")
                list_kind = wanted
            html.append(f"<li>{_inline((bullet or ordered).group(1))}</li>")
            continue

        # Hanging continuation of the item or quote we were just in.
        if list_kind is not None and html and html[-1].startswith("<li>"):
            html[-1] = html[-1][: -len("</li>")] + " " + _inline(stripped) + "</li>"
            continue
        if blockquote and not paragraph:
            blockquote.append(stripped)
            continue

        close_table()
        paragraph.append(stripped)

    if in_code:
        html.append("<pre><code>" + _escape("\n".join(code)) + "</code></pre>")
    flush_block()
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
def _make_handler(bundle: dict, docs: dict[str, str], origin: str = ""):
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

        def _base_url(self) -> str:
            """Absolute origin for this request, honouring a reverse proxy."""
            proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
            host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()
            if not proto:
                proto = "https" if self.headers.get("X-Forwarded-Ssl") == "on" else "http"
            if not host:
                port = self.server.server_address[1]
                return origin or f"http://localhost:{port}"
            return f"{proto}://{host}"

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            sys.stderr.write("[web] " + (format % args) + "\n")

        # -- routing -------------------------------------------------
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                return self._page("index.html")
            if path == "/api/examples":
                return self._json({"ok": True, "examples": _examples()})
            if path == f"/download/{TARBALL_NAME}":
                return self._send(
                    200,
                    bundle["tarball"],
                    MIME[".tar.gz"],
                    {"Content-Disposition": f'attachment; filename="{TARBALL_NAME}"'},
                )
            if path == f"/download/{ARCHIVE_NAME}":
                return self._send(
                    200,
                    bundle["archive"],
                    MIME[".zip"],
                    {"Content-Disposition": f'attachment; filename="{ARCHIVE_NAME}"'},
                )
            if path == f"/download/{TARBALL_NAME}.sha256":
                body = f"{bundle['sha256']}  {TARBALL_NAME}\n".encode("utf-8")
                return self._send(200, body, MIME[".txt"])
            if path == "/install.sh":
                script = install_script(self._base_url(), bundle["sha256"])
                return self._send(200, script.encode("utf-8"), MIME[".sh"])
            if path == "/install.ps1":
                script = install_ps1(self._base_url(), bundle["sha256"])
                return self._send(200, script.encode("utf-8"), MIME[".txt"])
            if path == "/install.json":
                # Machine-readable install metadata, for packaging and mirrors.
                return self._json(
                    {
                        "version": VERSION,
                        "package": PACKAGE_DIR,
                        "tarball": f"{self._base_url()}/download/{TARBALL_NAME}",
                        "zip": f"{self._base_url()}/download/{ARCHIVE_NAME}",
                        "sha256": bundle["sha256"],
                        "bytes": len(bundle["tarball"]),
                        "install": f"curl -fsSL {self._base_url()}/install.sh | sh",
                        "install_windows": f"irm {self._base_url()}/install.ps1 | iex",
                        "requires": "python>=3.11",
                    }
                )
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
        def _page(self, relative: str) -> None:
            """Serves an HTML file with the request's own origin substituted in.

            The install one-liner has to name the host the visitor actually
            reached — `localhost` when served locally, the real domain behind
            a reverse proxy. `__FAS_ORIGIN__` is the placeholder for that.
            """
            path = (WEB_ROOT / relative).resolve()
            if not path.is_file():
                return self._error(404, "not found")
            body = (
                path.read_text(encoding="utf-8")
                .replace("__FAS_ORIGIN__", self._base_url())
                .replace("__FAS_TARBALL__", TARBALL_NAME)
            )
            return self._send(200, body.encode("utf-8"), MIME[".html"])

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
            title = DOC_TITLES.get(relative, relative)
            body = _doc_shell(relative, title, render_markdown(text), self._base_url())
            self._send(200, body.encode("utf-8"), MIME[".html"])

        def _example_file(self, relative: str) -> None:
            candidate = (ROOT / "examples" / relative).resolve()
            if not str(candidate).startswith(str((ROOT / "examples").resolve())):
                return self._error(403, "outside the examples directory")
            if not candidate.is_file():
                return self._error(404, "not found")
            self._send(200, candidate.read_bytes(), "text/plain; charset=utf-8")

    return Handler, ThreadingHTTPServer


DOC_TITLES = {
    "language": "Language specification",
    "architecture": "Architecture",
    "stdlib": "Standard library",
    "tour": "Twenty-minute tour",
    "readme": "README",
}


def _doc_shell(slug: str, title: str, body: str, origin: str) -> str:
    """Wraps rendered Markdown in the site chrome, so docs feel like part of it."""
    links = "".join(
        f'<a href="/docs/{key}">{label}</a>' for key, label in DOC_TITLES.items()
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>FAS+ — {title}</title>"
        f"<meta name='description' content='FAS+ documentation: {title}.'>"
        "<link rel='stylesheet' href='/style.css'>"
        "<link rel='icon' href='/mark.svg' type='image/svg+xml'></head><body>"
        "<div class='backdrop' aria-hidden='true'><div class='backdrop-glow'></div></div>"
        "<header class='topbar'><div class='topbar-inner'>"
        "<a class='brand' href='/'><img src='/mark.svg' alt='' class='brand-mark' width='46' height='32'>"
        "<span class='brand-name'>FAS<span class='brand-plus'>+</span></span></a>"
        f"<nav class='nav' aria-label='Documentation'>{links}</nav>"
        "<div class='topbar-actions'>"
        f"<a class='button small' href='/'>&larr; Site</a>"
        f"<a class='button primary small' href='{origin}/#install'>Install</a>"
        "</div></div></header>"
        f"<main><article class='doc'>{body}</article></main>"
        "<footer class='footer'><div class='shell'><div class='footer-bottom'>"
        f"<span>FAS+ {VERSION} · docs generated from the repository</span>"
        "<span class='footer-note'><a href='/'>fasplus</a> · "
        "<a href='/docs/tour'>tour</a> · "
        "<a href='/docs/language'>spec</a> · "
        "<a href='/docs/stdlib'>stdlib</a></span>"
        "</div></div></footer></body></html>"
    )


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


def _detect_origin(host: str, port: int) -> str:
    """Best guess at the URL a visitor used, before any request arrives."""
    if os.environ.get("FAS_PUBLIC_URL"):
        return os.environ["FAS_PUBLIC_URL"].rstrip("/")
    if host in ("0.0.0.0", "::", ""):
        return f"http://localhost:{port}"
    shown = "localhost" if host in ("127.0.0.1", "::1") else host
    return f"http://{shown}:{port}"


def serve(host: str = "0.0.0.0", port: int = 8000, public_url: str = "") -> int:
    bundle = install_bundle()
    origin = (public_url or _detect_origin(host, port)).rstrip("/")
    Handler, server_class = _make_handler(bundle, DOCS, origin)
    try:
        server = server_class((host, port), Handler)
    except OSError as exc:
        print(f"fas: cannot listen on {host}:{port}: {exc}", file=sys.stderr)
        return 1
    print(f"FAS+ {VERSION} web — serving on http://{host}:{port}")
    print(f"  landing page  http://localhost:{port}/")
    print(f"  playground    http://localhost:{port}/#playground")
    print(f"  install       curl -fsSL http://localhost:{port}/install.sh | sh")
    print(f"  download      http://localhost:{port}/download/{TARBALL_NAME} ({len(bundle['tarball']) / 1024:.0f} KiB)")
    print(f"  checksum      sha256 {bundle['sha256'][:16]}…")
    print("  press Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


def build_site(output: Path, public_url: str = "") -> int:
    """Writes a static copy of the site (no playground execution) to `output`.

    `public_url` is baked into the install one-liner; without it the site falls
    back to `FAS_PUBLIC_URL`, and then to a localhost URL so the export still
    works as a local preview.
    """
    origin = (public_url or os.environ.get("FAS_PUBLIC_URL", "")).rstrip("/")
    if output.exists():
        shutil.rmtree(output)
    shutil.copytree(WEB_ROOT, output)
    for page in output.glob("*.html"):
        text = page.read_text(encoding="utf-8")
        if "__FAS_ORIGIN__" in text or "__FAS_TARBALL__" in text:
            page.write_text(
                text.replace("__FAS_ORIGIN__", origin or "http://localhost:8000")
                .replace("__FAS_TARBALL__", TARBALL_NAME),
                encoding="utf-8",
            )
    bundle = install_bundle(origin)
    (output / "download").mkdir(exist_ok=True)
    (output / "download" / ARCHIVE_NAME).write_bytes(bundle["archive"])
    (output / "download" / TARBALL_NAME).write_bytes(bundle["tarball"])
    (output / "download" / f"{TARBALL_NAME}.sha256").write_text(
        f"{bundle['sha256']}  {TARBALL_NAME}\n", encoding="utf-8"
    )
    (output / "install.sh").write_text(install_script(origin, bundle["sha256"]), encoding="utf-8")
    (output / "install.ps1").write_text(install_ps1(origin, bundle["sha256"]), encoding="utf-8")
    (output / "install.json").write_text(
        json.dumps(
            {
                "version": VERSION,
                "package": PACKAGE_DIR,
                "tarball": f"{origin or ''}/download/{TARBALL_NAME}",
                "zip": f"{origin or ''}/download/{ARCHIVE_NAME}",
                "sha256": bundle["sha256"],
                "bytes": len(bundle["tarball"]),
                "install": f"curl -fsSL {origin or ''}/install.sh | sh",
                "install_windows": f"irm {origin or ''}/install.ps1 | iex",
                "requires": "python>=3.11",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    for slug, name in DOCS.items():
        text = (ROOT / name).read_text(encoding="utf-8")
        page = _doc_shell(slug, DOC_TITLES.get(slug, slug), render_markdown(text), origin or "http://localhost:8000")
        (output / f"{slug}.html").write_text(page, encoding="utf-8")
    print(f"wrote {output} (open {output / 'index.html'})")
    if not origin:
        print("note: install one-liner points at http://localhost:8000 — pass `--public https://your.domain` for a real deployment")
    return 0
