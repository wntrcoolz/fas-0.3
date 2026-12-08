"""`fas doc` — generate HTML reference documentation from FAS+ doc comments.

Documentation is extracted from the AST, not by pattern-matching text: doc
comments are already attached to declarations by the lexer, so the generated
page always reflects the declarations the compiler actually sees.

Output
------
``docs/api/index.html``      one page listing every module, type and function
``docs/api/<module>.html``   per-source-file pages with anchors per symbol
``docs/api/docs.css``        the stylesheet used by the pages
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import escape
from pathlib import Path

from . import ast, lexer, parser
from .diagnostics import DiagnosticBag


@dataclass
class DocItem:
    kind: str
    name: str
    signature: str
    doc: str
    children: list["DocItem"] = field(default_factory=list)


@dataclass
class DocModule:
    name: str
    path: str
    summary: str
    items: list[DocItem] = field(default_factory=list)


_CSS = """
:root { --bg:#0f1115; --panel:#171a21; --text:#e6e8ee; --muted:#9aa3b2; --accent:#5fd1a4; }
* { box-sizing: border-box; }
body { margin:0; font:16px/1.6 "Inter", system-ui, sans-serif; background:var(--bg); color:var(--text); }
header { padding:2.5rem 2rem 1.5rem; border-bottom:1px solid #232833; }
header h1 { margin:0 0 .25rem; font-size:1.9rem; }
header p { margin:0; color:var(--muted); }
main { max-width:60rem; margin:0 auto; padding:2rem; }
section { background:var(--panel); border:1px solid #232833; border-radius:12px; padding:1.25rem 1.5rem; margin-bottom:1.25rem; }
h2 { margin:0 0 .5rem; font-size:1.15rem; }
.tag { display:inline-block; font-size:.72rem; text-transform:uppercase; letter-spacing:.08em;
       color:var(--accent); border:1px solid #2c5c47; border-radius:999px; padding:.1rem .55rem; margin-right:.5rem; }
code, pre { font-family:"JetBrains Mono", ui-monospace, monospace; font-size:.9rem; }
pre { background:#0b0d11; padding:.9rem 1rem; border-radius:8px; overflow-x:auto; border:1px solid #1d222b; }
.doc { color:var(--muted); white-space:pre-wrap; margin:.5rem 0 0; }
a { color:var(--accent); text-decoration:none; }
nav ul { list-style:none; padding:0; columns:2; }
"""


def _type_text(node) -> str:
    if node is None:
        return "Unit"
    if isinstance(node, ast.NamedType):
        base = ".".join(node.path)
        if node.args:
            return base + "<" + ", ".join(_type_text(a) for a in node.args) + ">"
        return base
    if isinstance(node, ast.OptionalType):
        return _type_text(node.inner) + "?"
    if isinstance(node, ast.ListType):
        return "[" + _type_text(node.elem) + "]"
    if isinstance(node, ast.ArrayType):
        return "[" + _type_text(node.elem) + "]" if node.size is None else f"[{_type_text(node.elem)}; {node.size}]"
    if isinstance(node, ast.MapType):
        return "{" + _type_text(node.key) + ": " + _type_text(node.value) + "}"
    if isinstance(node, ast.SetType):
        return "{" + _type_text(node.elem) + "}"
    if isinstance(node, ast.TupleType):
        return "(" + ", ".join(_type_text(e) for e in node.elems) + ")"
    if isinstance(node, ast.FuncType):
        params = ", ".join(_type_text(p) for p in node.params)
        return f"function({params})" + (f" -> {_type_text(node.ret)}" if node.ret else "")
    if isinstance(node, ast.SelfType):
        return "Self"
    return "?"


def _signature(fn: ast.FunctionDecl) -> str:
    if fn.is_extern:
        prefix = "extern function"
    else:
        prefix = "async function" if fn.is_async else "function"
    generics = ""
    if fn.type_params:
        generics = "<" + ", ".join(p.name for p in fn.type_params) + ">"
    params = []
    for param in fn.params:
        text = f"{param.name}: {_type_text(param.type_ann)}"
        if param.variadic:
            text = f"...{text}"
        if param.default is not None:
            text += " = ..."
        params.append(text)
    ret = f" -> {_type_text(fn.ret)}" if fn.ret is not None else ""
    return f"{prefix} {fn.name}{generics}({', '.join(params)}){ret}"


def _collect(module: ast.Module, path: str) -> DocModule:
    doc = DocModule(module.name, path, module.doc or "")
    for item in module.items:
        if isinstance(item, ast.FunctionDecl) and item.is_public:
            doc.items.append(DocItem("function", item.name, _signature(item), item.doc or ""))
        elif isinstance(item, ast.ConstDecl) and item.is_public:
            doc.items.append(
                DocItem("constant", item.name, f"const {item.name}: {_type_text(item.type_ann)}", "")
            )
        elif isinstance(item, ast.StructDecl) and item.is_public:
            entry = DocItem("struct", item.name, f"struct {item.name}", item.doc or "")
            for field_decl in item.fields:
                entry.children.append(
                    DocItem("field", field_decl.name, f"{field_decl.name}: {_type_text(field_decl.type_ann)}", field_decl.doc or "")
                )
            doc.items.append(entry)
        elif isinstance(item, ast.EnumDecl) and item.is_public:
            entry = DocItem("enum", item.name, f"enum {item.name}", item.doc or "")
            for variant in item.variants:
                payload = ""
                if variant.payload:
                    payload = "(" + ", ".join(_type_text(p) for p in variant.payload) + ")"
                entry.children.append(DocItem("variant", variant.name, f"{variant.name}{payload}", variant.doc or ""))
            doc.items.append(entry)
        elif isinstance(item, ast.InterfaceDecl) and item.is_public:
            entry = DocItem("interface", item.name, f"interface {item.name}", item.doc or "")
            for method in item.methods:
                entry.children.append(DocItem("method", method.name, _signature(method), method.doc or ""))
            doc.items.append(entry)
        elif isinstance(item, ast.TypeAlias) and item.is_public:
            doc.items.append(
                DocItem("type", item.name, f"type {item.name} = {_type_text(item.target)}", "")
            )
    return doc


def _render_item(item: DocItem) -> str:
    anchor = f"{item.kind}-{item.name}".replace(" ", "-")
    parts = [f'<section id="{escape(anchor)}">']
    parts.append(f'<h2><span class="tag">{escape(item.kind)}</span>{escape(item.name)}</h2>')
    parts.append(f"<pre><code>{escape(item.signature)}</code></pre>")
    if item.doc:
        parts.append(f'<p class="doc">{escape(item.doc)}</p>')
    for child in item.children:
        parts.append('<div style="margin-left:1rem">')
        parts.append(f'<pre><code>{escape(child.signature)}</code></pre>')
        if child.doc:
            parts.append(f'<p class="doc">{escape(child.doc)}</p>')
        parts.append("</div>")
    parts.append("</section>")
    return "\n".join(parts)


def _page(title: str, body: str, relative: str = "") -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} — FAS+ API</title>
<link rel="stylesheet" href="{relative}docs.css">
</head>
<body>
<header><h1>{escape(title)}</h1><p>Generated by <code>fas doc</code> from source doc comments.</p></header>
<main>
{body}
</main>
</body>
</html>
"""


def generate_docs(root: Path, out_dir: Path | None = None) -> list[Path]:
    root = Path(root)
    out_dir = Path(out_dir or root / "docs" / "api")
    files = [root] if root.is_file() else sorted(root.rglob("*.fas"))
    modules: list[DocModule] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        bag = DiagnosticBag()
        tokens = lexer.tokenize(text, 0, bag)
        module = parser.parse(tokens, bag, 0, path.stem)
        if bag.has_errors:
            continue
        doc = _collect(module, str(path))
        if doc.items or doc.summary:
            modules.append(doc)
    if not modules:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "docs.css").write_text(_CSS.strip() + "\n", encoding="utf-8")
    written: list[Path] = []
    nav = []
    for module in modules:
        page_name = module.name.replace(".", "-") + ".html"
        nav.append(f'<li><a href="{escape(page_name)}">{escape(module.name)}</a> — {len(module.items)} items</li>')
        body = [f'<p class="doc">{escape(module.summary)}</p>'] if module.summary else []
        body.extend(_render_item(item) for item in module.items)
        page = out_dir / page_name
        page.write_text(_page(module.name, "\n".join(body)), encoding="utf-8")
        written.append(page)
    index_body = "<section><h2>Modules</h2><nav><ul>" + "".join(nav) + "</ul></nav></section>"
    index = out_dir / "index.html"
    index.write_text(_page("FAS+ standard library", index_body), encoding="utf-8")
    written.insert(0, index)
    return written
