/* FAS+ playground.
 *
 * A textarea on top of a <pre> for the coloured text, and /api/run on the
 * server for execution. No build step, no dependencies — matching the rest of
 * the site.
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const editor = $("editor");
  const highlight = $("highlight");
  const gutter = $("gutter");
  const stdoutEl = $("stdout");
  const stderrEl = $("stderr");
  const statusEl = $("status");
  const timingEl = $("timing");
  const exampleSelect = $("examples");
  const runButton = $("run");
  const formatButton = $("format");
  const resetButton = $("reset");

  if (!editor) return;

  const INITIAL = editor.value;
  let busy = false;

  /* ---------------------------------------------------------------- */
  /* Syntax highlighting                                               */
  /* ---------------------------------------------------------------- */
  const KEYWORDS = new Set([
    "function", "let", "var", "const", "if", "else", "match", "for", "while",
    "loop", "return", "break", "continue", "struct", "enum", "interface",
    "impl", "import", "pub", "async", "await", "spawn", "extern", "type",
    "unsafe", "where", "in", "self", "true", "false", "mut",
  ]);

  const TYPES = new Set([
    "Int", "Int8", "Int16", "Int32", "Int64",
    "UInt8", "UInt16", "UInt32", "UInt64",
    "Float", "Float32", "Float64", "Bool", "String", "Char", "Unit", "Any",
    "Task", "Option", "Result",
  ]);

  const escapeHtml = (text) =>
    text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

  const span = (cls, text) => `<span class="${cls}">${escapeHtml(text)}</span>`;

  function tokenizeLine(line) {
    let out = "";
    let i = 0;
    while (i < line.length) {
      const rest = line.slice(i);

      /* Comments run to the end of the line. */
      if (rest.startsWith("//")) {
        out += span("tok-com", rest);
        break;
      }

      const ch = line[i];

      /* Strings. */
      if (ch === '"' || ch === "'") {
        let j = i + 1;
        while (j < line.length) {
          if (line[j] === "\\") { j += 2; continue; }
          if (line[j] === ch) { j += 1; break; }
          j += 1;
        }
        out += span("tok-str", line.slice(i, j));
        i = j;
        continue;
      }

      /* Numbers. */
      const number = /^(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)/.exec(rest);
      if (number) {
        out += span("tok-num", number[0]);
        i += number[0].length;
        continue;
      }

      /* Identifiers and keywords. */
      const word = /^[A-Za-z_][A-Za-z0-9_]*/.exec(rest);
      if (word) {
        const text = word[0];
        const after = line.slice(i + text.length).trimStart();
        if (KEYWORDS.has(text)) {
          out += span("tok-key", text);
        } else if (TYPES.has(text)) {
          out += span("tok-type", text);
        } else if (after.startsWith("(")) {
          out += span("tok-fn", text);
        } else {
          out += escapeHtml(text);
        }
        i += text.length;
        continue;
      }

      /* Operators and punctuation. */
      const op = /^(?:=>|->|\.\.=|\.\.|==|!=|<=|>=|&&|\|\||\+=|-=|\*=|\/=|%=|<<|>>|::)/.exec(rest);
      if (op) {
        out += span("tok-op", op[0]);
        i += op[0].length;
        continue;
      }

      out += escapeHtml(ch);
      i += 1;
    }
    return out;
  }

  function paint() {
    const text = editor.value;
    highlight.innerHTML = tokenizeLine(text) + "\n";
    const lines = text.split("\n").length;
    gutter.textContent = Array.from({ length: lines }, (_, i) => i + 1).join("\n");
    syncScroll();
  }

  function syncScroll() {
    highlight.scrollTop = editor.scrollTop;
    highlight.scrollLeft = editor.scrollLeft;
    gutter.scrollTop = editor.scrollTop;
  }

  /* ---------------------------------------------------------------- */
  /* Editor behaviour                                                  */
  /* ---------------------------------------------------------------- */
  editor.addEventListener("input", paint);
  editor.addEventListener("scroll", syncScroll);

  editor.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      run();
      return;
    }
    if (event.key === "Tab") {
      event.preventDefault();
      const start = editor.selectionStart;
      const end = editor.selectionEnd;
      editor.value = editor.value.slice(0, start) + "    " + editor.value.slice(end);
      editor.selectionStart = editor.selectionEnd = start + 4;
      paint();
    }
  });

  /* ---------------------------------------------------------------- */
  /* Output                                                            */
  /* ---------------------------------------------------------------- */
  function setStatus(text, kind) {
    statusEl.textContent = text;
    statusEl.className = "status" + (kind ? " " + kind : "");
  }

  function showPane(name) {
    document.querySelectorAll(".tab").forEach((tab) => {
      tab.classList.toggle("active", tab.dataset.pane === name);
    });
    stdoutEl.classList.toggle("active", name === "stdout");
    stderrEl.classList.toggle("active", name === "stderr");
  }

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => showPane(tab.dataset.pane));
  });

  function render(result) {
    stdoutEl.textContent = result.stdout || "";
    stderrEl.textContent = result.stderr || "";
    stderrEl.classList.toggle("err", Boolean(result.stderr));
    timingEl.textContent = result.ms != null ? `${result.ms} ms` : "";

    if (result.ok) {
      setStatus("ok", "ok");
      if (result.stderr) showPane("stderr");
      else showPane("stdout");
    } else {
      setStatus(result.phase === "compile" ? "compile error" : "runtime error", "err");
      showPane("stderr");
    }
  }

  /* ---------------------------------------------------------------- */
  /* API calls                                                         */
  /* ---------------------------------------------------------------- */
  async function post(path, payload) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try {
        const body = await response.json();
        if (body && body.error) message = body.error;
      } catch (_) { /* keep the status text */ }
      return { ok: false, phase: "server", stdout: "", stderr: message + "\n" };
    }
    return response.json();
  }

  async function run() {
    if (busy) return;
    busy = true;
    runButton.disabled = true;
    setStatus("running…", "busy");
    const started = performance.now();
    try {
      const result = await post("/api/run", { source: editor.value });
      render(result);
      if (result.ms == null) timingEl.textContent = `${Math.round(performance.now() - started)} ms`;
    } catch (error) {
      render({
        ok: false,
        phase: "network",
        stdout: "",
        stderr: `Cannot reach the FAS+ server: ${error.message}\nIs \`fas web\` still running?`,
      });
    } finally {
      busy = false;
      runButton.disabled = false;
    }
  }

  async function formatSource() {
    if (busy) return;
    busy = true;
    setStatus("formatting…", "busy");
    try {
      const result = await post("/api/format", { source: editor.value });
      if (result.ok) {
        editor.value = result.source;
        paint();
        setStatus("formatted", "ok");
      } else {
        setStatus("could not format", "err");
        stderrEl.textContent = result.error || "the formatter rejected this source";
        stderrEl.classList.add("err");
        showPane("stderr");
      }
    } catch (error) {
      setStatus("could not format", "err");
    } finally {
      busy = false;
    }
  }

  runButton.addEventListener("click", run);
  formatButton.addEventListener("click", formatSource);
  resetButton.addEventListener("click", () => {
    editor.value = INITIAL;
    paint();
    stdoutEl.textContent = "";
    stderrEl.textContent = "";
    timingEl.textContent = "";
    showPane("stdout");
    setStatus("ready");
  });

  /* ---------------------------------------------------------------- */
  /* Example picker                                                    */
  /* ---------------------------------------------------------------- */
  async function loadExamples() {
    try {
      const response = await fetch("/api/examples");
      const body = await response.json();
      if (!body.ok) return;
      exampleSelect.innerHTML = "";
      body.examples.forEach((example) => {
        const option = document.createElement("option");
        option.value = example.url;
        option.textContent = example.name;
        option.title = example.title;
        exampleSelect.appendChild(option);
      });
    } catch (_) {
      /* The picker is a convenience; the editor works without it. */
    }
  }

  exampleSelect.addEventListener("change", async () => {
    const url = exampleSelect.value;
    if (!url) return;
    try {
      const response = await fetch(url);
      editor.value = await response.text();
      paint();
      setStatus(`loaded ${url.replace("/files/", "")}`);
      showPane("stdout");
      stdoutEl.textContent = "";
      stderrEl.textContent = "";
      timingEl.textContent = "";
    } catch (error) {
      setStatus("could not load example", "err");
    }
  });

  /* ---------------------------------------------------------------- */
  /* Copy buttons                                                      */
  /* ---------------------------------------------------------------- */
  document.querySelectorAll(".copy").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(button.dataset.copy || "");
        const original = button.textContent;
        button.textContent = "copied";
        setTimeout(() => (button.textContent = original), 1200);
      } catch (_) {
        button.textContent = "select & copy";
      }
    });
  });

  /* ---------------------------------------------------------------- */
  /* OS tabs on the install panel                                      */
  /* ---------------------------------------------------------------- */
  const osTabs = document.querySelectorAll(".os-tab");
  osTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      osTabs.forEach((other) => {
        const on = other === tab;
        other.classList.toggle("active", on);
        other.setAttribute("aria-selected", on ? "true" : "false");
      });
      document.querySelectorAll(".os-pane").forEach((pane) => {
        pane.classList.toggle("active", pane.dataset.pane === tab.dataset.os);
      });
    });
  });

  /* ---------------------------------------------------------------- */
  paint();
  loadExamples();
})();
