"""Build the browser demonstration of labmux (``site/``) from the repository.

    python examples/browser/build.py [--repo DIR] [--target artifact|web] [--out DIR]

``--repo``: the labmux source tree (default: the environment variable ``LABMUX_REPO``, else the
repository that holds this folder as ``examples/browser/``).  ``--target``: ``artifact`` (default)
for a claude.ai artifact, where the page asks Claude on the viewer's own Claude account and may
contact no other address; ``web`` for an ordinary website (GitHub Pages), which also offers Claude
with the visitor's own Anthropic API key and therefore ships the Claude API library (``vendor/``,
below).  ``--out``: where to write the site, emptied first (default: ``site/`` in this folder for
the artifact target, ``site-web/`` for the web target).

What it writes, and nothing else:

* ``index.html``, ``app.js``, ``dom.js``, ``sse.js``, ``markdown.js``,
  ``app.css``, ``favicon.svg``: labmux's own console page (``src/labmux/web/static/``),
  changed only by the exact replacements listed in :data:`CHANGES` - each must
  match the source exactly once, or the build stops and says which.
* ``bridge.js``, ``page.css``: this demonstration's own script and styles
  (``page/``).
* ``python.json``: labmux's package as text - every file under
  ``src/labmux`` except byte-code - plus this demonstration's Python glue
  (``page/labmux_browser.py``) and the demo bench (``examples/demo/lab.yaml``).
  The page writes them into Pyodide's file system at start.
* ``pyodide/``: the Python runtime, Pyodide v0.29.0, so that the page needs
  nothing from another host (the viewer of a published page lets a page fetch
  only its own files, and serves scripts, JSON, text and WebAssembly but no
  archives).  ``pyodide.js``, ``pyodide.asm.js`` and ``pyodide.asm.wasm`` are
  Pyodide's own files, unchanged.  Its archives - the standard library and
  the packages labmux needs - are shipped as what is in them:
  ``stdlib.json`` and ``packages.json`` hold their text files, ``wasm/`` their
  compiled parts (each a WebAssembly module).  The page puts each archive
  back together (:func:`assemble` here, the same function in ``bridge.js``)
  and hands it to Pyodide when Pyodide asks for it.
* ``manifest.json``: what the page downloads at start, with sizes (for the
  progress line), and the size and SHA-256 of every archive it must end up
  with.
* ``THIRD-PARTY-NOTICES.txt``: what software the page carries, under which
  licences.
* ``vendor/anthropic-sdk.js`` and ``vendor/anthropic-sdk-LICENSES.txt`` (``--target web`` only):
  the official Anthropic TypeScript SDK bundled into one browser ES module by ``sdk/`` (``npm ci``
  then ``npm run build`` there; this script runs them when the module is missing or was built from
  another version), and the licence texts of everything in it.  The page loads the module only when
  the visitor first uses the API-key way.  ``--target artifact`` ships neither, and nothing in the
  page then names them.

No archive is shipped: the site must not contain a .whl, .zip or .tar file.

Pyodide's files are read from ``runtime/pyodide-0.29.0/`` (downloaded once
from cdn.jsdelivr.net/pyodide/v0.29.0/full/); each is checked against the
SHA-256 pinned here (:data:`PYODIDE_CORE`, the same bytes as in the npm
package ``pyodide@0.29.0``) or in Pyodide's own lock file.

The repository is only read.  The git commands run change nothing: ``git
rev-parse HEAD`` records which commit the page was built from, and ``git diff
--quiet HEAD`` with ``git ls-files --others --exclude-standard`` find whether
what the page carries differs from that commit (then the commit is recorded
with ``+dirty`` after it).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
import zlib
from email.parser import HeaderParser
from pathlib import Path
from typing import Any

__all__ = [
    "CHANGES",
    "PACKAGES",
    "PYODIDE_CORE",
    "PYODIDE_VERSION",
    "TARGETS",
    "assemble",
    "build",
    "default_out",
    "default_repo",
    "needed_packages",
    "sdk_bundle",
]

HERE = Path(__file__).resolve().parent
#: The repository that holds this folder as ``examples/browser/``: the labmux tree built from by default.
REPO_ROOT = HERE.parent.parent
STATIC = Path("src/labmux/web/static")
PACKAGE = Path("src/labmux")
BENCH = Path("examples/demo/lab.yaml")
ARCHIVES = (".whl", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".egg")

#: ``artifact``: a claude.ai artifact (Claude on the viewer's account only).  ``web``: an ordinary website
#: (also Claude with the visitor's own API key, through the Claude API library in ``vendor/``).
TARGETS = ("artifact", "web")
SDK_DIR = HERE / "sdk"
#: Where the web target ships the Claude API library, and the line in bridge.js that names it (the
#: artifact target leaves the line as it is: an empty name, so the page never offers the API-key way).
SITE_SDK = "vendor/anthropic-sdk.js"
SITE_SDK_LICENCES = "vendor/anthropic-sdk-LICENSES.txt"
SDK_LINE = 'const SDK_MODULE = ""; // build.py --target web names the Claude API library here'

PYODIDE_VERSION = "0.29.0"
RUNTIME = HERE / "runtime" / f"pyodide-{PYODIDE_VERSION}"
#: Pyodide's own files and their SHA-256: the same bytes on cdn.jsdelivr.net/pyodide/v0.29.0/full/ and in the
#: npm package pyodide@0.29.0.  (The packages are checked against the SHA-256 in pyodide-lock.json.)
PYODIDE_CORE = {
    "pyodide.js": "4b189b200cd62705bded5c3982e8ea9edfb4757aae03308f13f7431009992554",
    "pyodide.asm.js": "f1e70077bd701757b2798fc57f540fe39cf23d36ee5cd7c1a9b3a6f35cf500a7",
    "pyodide.asm.wasm": "615172c6b2f5efe53e41d0201a98eb37c1f3aa7675d11cb06b6079b3a6b2bef5",
    "python_stdlib.zip": "e389fbdc394a00d31ff0624386c9e3e52e04727130ac73597a99c477afe4f1ca",
    "pyodide-lock.json": "701557726114e9a968d2088153414b2f126b8631aa734ed98eaf1797d4e4d087",
}
#: What the page asks Pyodide to load (bridge.js has the same list); their dependencies come from the lock file.
PACKAGES = ("pydantic", "pyyaml", "jsonschema", "typing-extensions", "starlette", "anyio")
WASM_MAGIC = b"\x00asm"

HONESTY = (
    "labmux running in your browser: every instrument is simulated, nothing leaves this page except "
    "the chat's messages to Claude, and a reload starts a fresh bench."
)
#: Shown inside a Claude viewer (bridge.js unhides it), whether or not the viewer offers Claude to the page.
VIEWER_NOTE = "An API key cannot be used here: pages inside claude.ai may not contact any other address."

OVERLAY = f"""<body>
<!-- Browser demonstration (build.py): the start overlay. Hidden by bridge.js once the lab runs. -->
<div id="page-boot" class="page-boot" role="status" aria-live="polite">
  <div class="page-boot-box">
    <h2>Starting the lab in your browser...</h2>
    <ol id="page-boot-steps" class="page-boot-steps">
      <li data-step="download">Downloading Python (Pyodide) and labmux, which come with this page
        <span id="page-boot-progress" class="page-boot-progress"></span></li>
      <li data-step="pyodide">Starting Python</li>
      <li data-step="packages">Installing labmux's dependencies
        (pydantic, PyYAML, jsonschema, Starlette, anyio)</li>
      <li data-step="labmux">Unpacking labmux and the demo bench</li>
      <li data-step="claude">Finding out how this page can reach Claude</li>
      <li data-step="lab">Starting the eleven simulated instruments</li>
      <li data-step="console">Starting the operator console</li>
    </ol>
    <p id="page-boot-slow" class="page-boot-slow" hidden></p>
    <p id="page-boot-error" class="page-boot-error" role="alert" hidden></p>
    <p class="page-honesty">{HONESTY}</p>
  </div>
</div>
"""

FOOTER = f"""<!-- Browser demonstration (build.py): the line that says what this page is. -->
<footer id="page-footer" class="page-footer">
  <p class="page-honesty">{HONESTY}</p>
  <p id="page-claude-status" class="page-claude-status">Claude: not known yet.</p>
  <label hidden>Claude model tier<select id="page-tier">
    <option value="quick">quick</option>
    <option value="default">default</option>
    <option value="complex">complex</option>
  </select></label>
@KEY_CONTROLS@  <p id="page-claude-note" class="page-claude-note" hidden>{VIEWER_NOTE}</p>
  <details class="page-notices">
    <summary>Software in this page</summary>
    <pre>@NOTICES@</pre>
  </details>
</footer>
@KEY_DIALOG@</body>"""

#: The web target's content security policy (a website such as GitHub Pages sets no such header; the claude.ai
#: viewer sets one of its own, and the artifact target gets none).  The browser then loads scripts, styles, images,
#: fonts and everything else only from the page's own address, and connects (fetch, XHR, WebSocket, EventSource)
#: only to it and to the Claude API.  Pyodide needs 'unsafe-eval' and 'wasm-unsafe-eval' to compile its
#: WebAssembly.  A policy cannot stop navigation: a link that is followed, or a script that changes the page's
#: address, is not covered (the page's own script does neither).  frame-ancestors has no effect in a <meta> policy
#: and is left out.
WEB_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-eval' 'wasm-unsafe-eval'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self' blob: https://api.anthropic.com; object-src 'none'; "
    "base-uri 'none'; form-action 'none'"
)
WEB_POLICY = f'<meta http-equiv="Content-Security-Policy" content="{WEB_CSP}">\n'

#: The web target's controls for the API-key way (bridge.js fills the model list and shows what applies).
KEY_CONTROLS = """  <label hidden>Claude model<select id="page-model"></select></label>
  <button type="button" id="page-key-button" class="btn btn-quiet page-key-button" hidden>Enter API key</button>
"""

#: The web target's dialog for the visitor's key.  No form: nothing is ever submitted anywhere.
KEY_DIALOG = """<!-- Browser demonstration (build.py, web target): the dialog for your own Anthropic API key. -->
<dialog id="page-key-dialog" class="page-key-dialog" aria-labelledby="page-key-title">
  <h2 id="page-key-title">Chat with Claude using your Anthropic API key</h2>
  <ul class="page-key-facts">
    <li>The key stays in this browser. It is sent only to api.anthropic.com, together with your
      messages to the chat and what the simulated lab reports.</li>
    <li>Usage is charged to the key's account.</li>
    <li>Create a key in the Claude Console:
      <a href="https://platform.claude.com/settings/keys" target="_blank" rel="noopener noreferrer">platform.claude.com/settings/keys</a>.</li>
  </ul>
  <p id="page-key-state" class="page-key-state"></p>
  <label class="page-key-field">Anthropic API key
    <input id="page-key-input" type="password" autocomplete="off" spellcheck="false" autocapitalize="off"></label>
  <label class="page-key-remember"><input id="page-key-remember" type="checkbox"> Remember in this browser</label>
  <p class="page-key-hint">Without that, the key is kept for this tab only and is gone when you reload. A remembered
    key is kept in this browser's storage for this site's address (<span id="page-key-origin">this site</span>),
    where other pages at that address could read it.</p>
  <p id="page-key-error" class="page-key-error" role="alert" hidden></p>
  <div class="page-key-buttons">
    <button type="button" id="page-key-use" class="btn btn-primary">Use this key</button>
    <button type="button" id="page-key-forget" class="btn">Forget the key</button>
    <button type="button" id="page-key-close" class="btn btn-quiet">Close</button>
  </div>
</dialog>
"""

#: (file, exact text, replacement, why).  Each text must occur exactly once in the source.
CHANGES: list[tuple[str, str, str, str]] = [
    (
        "index.html",
        '<meta charset="utf-8">\n',
        '<meta charset="utf-8">\n@WEB_POLICY@',
        "The web target's content security policy goes first in <head>, before anything is loaded.",
    ),
    (
        "index.html",
        '<link rel="icon" href="/favicon.svg" type="image/svg+xml">',
        '<link rel="icon" href="favicon.svg" type="image/svg+xml">',
        "The page is served under a path of its own, not at the root: files are loaded relative to it.",
    ),
    (
        "index.html",
        '<link rel="stylesheet" href="/app.css">',
        '<link rel="stylesheet" href="app.css">\n<link rel="stylesheet" href="page.css">',
        "Relative path; the demonstration's own styles (start overlay, footer).",
    ),
    (
        "index.html",
        '<script type="module" src="/app.js"></script>',
        '<script src="bridge.js"></script>\n<script type="module" src="app.js"></script>',
        "Relative path; the bridge runs first, so that the console's requests reach the lab in the page.",
    ),
    (
        "index.html",
        "<body>\n",
        OVERLAY,
        "The start overlay: what is being loaded, and a plain message if it fails.",
    ),
    (
        "index.html",
        "</body>",
        FOOTER,
        "The line that says what this page is, and the choice of Claude's model tier.",
    ),
    (
        "index.html",
        "A sign-in code came with the link you opened.\n        It has been removed from the address bar.",
        "This page made its own sign-in code when it started the lab,\n        so only your name is needed.",
        "The code does not come with a link here (an artifact's address keeps only a plain #name); the "
        "page made it, and the note says so.",
    ),
    (
        "app.js",
        '  const nameInput = $("signin-name");\n',
        "  // Browser demonstration (build.py): the page made the token and gives it as a link would.\n"
        "  if (!pendingToken && globalThis.labmuxPage) pendingToken = globalThis.labmuxPage.signInToken();\n"
        '  const nameInput = $("signin-name");\n',
        "Sign-in without typing a code: the console's own path for a code that came with the link.",
    ),
    (
        "app.js",
        '          h("li", { text: "Or operate the lab from an MCP client; its requests still come to '
        'this page for your decision." }),\n',
        "          // Browser demonstration (build.py): no MCP client can reach a lab inside a web page.\n"
        "          null,\n",
        "Untrue here: there is no server an MCP client could connect to. The page's own remedies say "
        "what works.",
    ),
]

STATIC_FILES = ("index.html", "app.js", "dom.js", "sse.js", "markdown.js", "app.css", "favicon.svg")
OWN_FILES = ("bridge.js", "page.css")


class BuildError(Exception):
    """The source has moved under a replacement, or something would be shipped that must not be."""


def _changed(name: str, text: str) -> str:
    for file, old, new, _why in CHANGES:
        if file != name:
            continue
        count = text.count(old)
        if count != 1:
            raise BuildError(
                f"{name}: expected exactly one occurrence of {old[:80]!r}, found {count}. The console's page "
                "has changed: update CHANGES in build.py."
            )
        text = text.replace(old, new)
    return text


def _package_files(repo: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    root = repo / PACKAGE
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        relative = path.relative_to(root.parent).as_posix()
        try:
            files[relative] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise BuildError(f"{relative} is not UTF-8 text; the page ships labmux as text only") from exc
    return files


#: What the page carries from the repository, for :func:`_commit`'s check of local changes.
CARRIED = ("src/labmux", "examples/browser/build.py", "examples/browser/page", "examples/demo/lab.yaml")


def _commit(repo: Path) -> str:
    """The commit the page is built from, with ``+dirty`` if what the page carries differs from it."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)

    try:
        head = git("rev-parse", "HEAD")
        if head.returncode != 0:
            return "unknown"
        changed = git("diff", "--quiet", "HEAD", "--", *CARRIED).returncode != 0
        added = git("ls-files", "--others", "--exclude-standard", "--", *CARRIED).stdout.strip() != ""
    except OSError:
        return "unknown"
    return head.stdout.strip() + ("+dirty" if changed or added else "")


# -- the Python runtime: Pyodide's own files, and its archives as what is in them ---------------


def assemble(entries: list[tuple[str, bytes]]) -> bytes:
    """An uncompressed zip archive of ``entries`` (name, content), in one fixed form.

    ``bridge.js`` has the same function and must write the same bytes (the manifest carries the
    SHA-256 of what this one writes, and the page checks what it assembled against it): entries in
    the given order, stored without compression, dated 1980-01-01, no extra fields, no comment.
    """
    if len(entries) > 0xFFFF:
        raise BuildError("too many files for one archive")
    body = bytearray()
    central = bytearray()
    for name, data in entries:
        raw = name.encode("utf-8")
        flags = 0 if name.isascii() else 0x0800
        crc = zlib.crc32(data) & 0xFFFFFFFF
        offset = len(body)
        body += struct.pack(
            "<IHHHHHIIIHH", 0x04034B50, 20, flags, 0, 0, 0x21, crc, len(data), len(data), len(raw), 0
        )
        body += raw + data
        central += struct.pack(
            "<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, flags, 0, 0, 0x21, crc, len(data), len(data), len(raw), 0, 0, 0, 0, 0, offset
        )  # fmt: skip
        central += raw
    if len(body) + len(central) > 0xFFFFFFFF:
        raise BuildError("an archive of this size needs a form this function does not write")
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(central), len(body), 0)
    return bytes(body + central + end)


def _checked(runtime: Path, name: str, sha256: str) -> bytes:
    path = runtime / name
    if not path.is_file():
        raise BuildError(
            f"{path} is missing: download it from https://cdn.jsdelivr.net/pyodide/v{PYODIDE_VERSION}/full/{name}"
        )
    data = path.read_bytes()
    found = hashlib.sha256(data).hexdigest()
    if found != sha256:
        raise BuildError(f"{path} is not the file expected (SHA-256 {found}, expected {sha256})")
    return data


def needed_packages(lock: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The lock file's entries for :data:`PACKAGES` and everything they depend on, in a stable order."""
    packages = lock["packages"]
    found: dict[str, dict[str, Any]] = {}

    def add(name: str) -> None:
        key = name.lower().replace("_", "-").replace(".", "-")
        if key in found:
            return
        if key not in packages:
            raise BuildError(f"Pyodide's lock file has no package {name!r}")
        found[key] = packages[key]
        for dependency in packages[key]["depends"]:
            add(dependency)

    for name in PACKAGES:
        add(name)
    return dict(sorted(found.items()))


def _contents(archive: str, data: bytes) -> tuple[list[tuple[str, str]], list[tuple[str, bytes]], list[str]]:
    """What is in one of Pyodide's archives: (text files, WebAssembly modules, byte-code left out)."""
    texts: list[tuple[str, str]] = []
    modules: list[tuple[str, bytes]] = []
    left_out: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        for info in source.infolist():
            if info.is_dir():
                continue
            name = info.filename
            content = source.read(info)
            if name.endswith((".pyc", ".pyo")):
                left_out.append(name)  # Python compiles the source beside it again
                continue
            if content[:4] == WASM_MAGIC:
                modules.append((name, content))
                continue
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise BuildError(f"{archive}: {name} is neither text nor a WebAssembly module") from exc
            if "\x00" in text or json.loads(json.dumps(text)).encode("utf-8") != content:
                raise BuildError(f"{archive}: {name} would not survive being shipped as text")
            texts.append((name, text))
    return texts, modules, left_out


def _module_file(package: str, member: str, taken: set[str]) -> str:
    stem = member.rsplit("/", 1)[-1].split(".", 1)[0]
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in f"{package}.{stem}".replace(".", "__", 1))
    name = f"wasm/{safe}.wasm"
    if name in taken:
        raise BuildError(f"two compiled parts would be shipped as {name}")
    taken.add(name)
    return name


def _notice_lines(archives: list[tuple[dict[str, Any], list[tuple[str, str]]]], python: str) -> str:
    lines = [
        "Software this page carries (all of it runs in your browser), and its licences.",
        "",
        f"Pyodide {PYODIDE_VERSION} - Python compiled to WebAssembly - Mozilla Public License 2.0.",
        f"  Unchanged; its source: https://github.com/pyodide/pyodide/tree/{PYODIDE_VERSION}",
        f"CPython {python} with its standard library (inside Pyodide) - Python Software Foundation License 2.0.",
        "  https://www.python.org/ - https://docs.python.org/3/license.html",
        "Emscripten's runtime (inside Pyodide) - MIT License / University of Illinois-NCSA Open Source License.",
        "  https://emscripten.org/",
        "",
        "Python packages, from Pyodide's distribution, unchanged (each one's full licence text is in",
        "pyodide/packages.json, among the files of its *.dist-info folder, where the package ships one):",
    ]
    for entry, texts in archives:
        if entry["package_type"] == "shared_library":
            continue
        metadata = next((text for name, text in texts if name.endswith(".dist-info/METADATA")), "")
        parsed = HeaderParser().parsestr(metadata)
        licence = parsed.get("License-Expression") or ""
        if not licence:
            classifiers = [
                c.split(" :: ")[-1] for c in parsed.get_all("Classifier", []) if c.startswith("License ::")
            ]
            short = (parsed.get("License") or "").strip().splitlines()
            licence = "; ".join(classifiers) or (short[0][:80] if short else "see its dist-info folder")
        lines.append(f"  {entry['name']} {entry['version']} - {licence}")
    lines += [
        "",
        "OpenSSL 1.1.1w (libcrypto and libssl; Python's ssl module needs them) - OpenSSL License and",
        "original SSLeay License. This product includes software developed by the OpenSSL Project for",
        "use in the OpenSSL Toolkit (http://www.openssl.org/). This product includes cryptographic",
        "software written by Eric Young (eay@cryptsoft.com).",
        "The compiled parts of pydantic-core and rpds-py (Rust) and of PyYAML (LibYAML, MIT License)",
        "contain further libraries under their own licences; see each project's repository.",
        "",
        "labmux itself - Apache License 2.0.",
    ]
    return "\n".join(lines) + "\n"


def _runtime(runtime: Path, out: Path) -> tuple[dict[str, Any], str]:
    """Write ``out/pyodide/`` and return (what the manifest says about it, the notices)."""
    target = out / "pyodide"
    (target / "wasm").mkdir(parents=True)
    core = {name: _checked(runtime, name, sha256) for name, sha256 in PYODIDE_CORE.items()}
    for name in ("pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm"):
        (target / name).write_bytes(core[name])
    lock = json.loads(core["pyodide-lock.json"])
    needed = needed_packages(lock)
    archives: dict[str, dict[str, Any]] = {}
    taken: set[str] = set()

    stdlib_texts, stdlib_modules, _ = _contents("python_stdlib.zip", core["python_stdlib.zip"])
    if stdlib_modules:
        raise BuildError("python_stdlib.zip holds compiled parts; this build expects text only")
    stdlib = assemble([(name, text.encode("utf-8")) for name, text in stdlib_texts])
    archives["python_stdlib.zip"] = {"bytes": len(stdlib), "sha256": hashlib.sha256(stdlib).hexdigest()}
    (target / "stdlib.json").write_text(
        json.dumps({"name": "python_stdlib.zip", "files": stdlib_texts}, ensure_ascii=False), encoding="utf-8"
    )

    shipped: list[dict[str, Any]] = []
    described: list[tuple[dict[str, Any], list[tuple[str, str]]]] = []
    entries: dict[str, dict[str, Any]] = {}
    for key, entry in needed.items():
        file_name = entry["file_name"]
        texts, modules, left_out = _contents(file_name, _checked(runtime, file_name, entry["sha256"]))
        parts = []
        for member, content in modules:
            file = _module_file(entry["name"], member, taken)
            (target / file).write_bytes(content)
            parts.append([member, file, len(content)])
        whole = assemble([(n, t.encode("utf-8")) for n, t in texts] + modules)
        archives[file_name] = {"bytes": len(whole), "sha256": hashlib.sha256(whole).hexdigest()}
        shipped.append({"name": file_name, "files": texts, "wasm": parts, "left_out": left_out})
        described.append((entry, texts))
        # The lock file the page gives Pyodide: the same entries, each with the SHA-256 of the archive as the
        # page assembles it (the original archive's is kept beside it, for the record).
        entries[key] = {
            **entry,
            "sha256": archives[file_name]["sha256"],
            "sha256_of_pyodides_archive": entry["sha256"],
        }
    (target / "packages.json").write_text(
        json.dumps(
            {"lock": {"info": lock["info"], "packages": entries}, "archives": shipped}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    return archives, _notice_lines(described, str(lock["info"]["python"]))


def default_repo() -> Path:
    """The labmux source tree to build from when none is given: ``LABMUX_REPO``, else :data:`REPO_ROOT`."""
    return Path(os.environ.get("LABMUX_REPO") or REPO_ROOT)


def default_out(target: str) -> Path:
    """Where a build of ``target`` goes when ``--out`` is not given: ``site/`` or ``site-web/`` in this folder."""
    return HERE / ("site-web" if target == "web" else "site")


# -- the Claude API library (web target only) ------------------------------------------------------


def _pinned_sdk(sdk_dir: Path) -> str:
    try:
        return str(
            json.loads((sdk_dir / "package.json").read_text(encoding="utf-8"))["dependencies"][
                "@anthropic-ai/sdk"
            ]
        )
    except (OSError, ValueError, KeyError) as exc:
        raise BuildError(
            f"{sdk_dir / 'package.json'} does not name the version of @anthropic-ai/sdk to bundle"
        ) from exc


def _bundle_info(sdk_dir: Path) -> dict[str, Any] | None:
    """What ``npm run build`` recorded about the module, if the module is there and is what it recorded."""
    dist = sdk_dir / "dist"
    try:
        info = json.loads((dist / "bundle.json").read_text(encoding="utf-8"))
        code = (dist / str(info["module"])).read_bytes()
        (dist / "THIRD-PARTY-LICENSES.txt").stat()
    except (OSError, ValueError, KeyError):
        return None
    if hashlib.sha256(code).hexdigest() != info.get("sha256"):
        return None
    return dict(info)


def _npm(sdk_dir: Path, *args: str) -> None:
    npm = shutil.which("npm")
    if npm is None or shutil.which("node") is None:
        raise BuildError(
            "the web target ships the Claude API library, which is bundled from sdk/ with Node.js and npm, and "
            "node or npm was not found on PATH. Install Node.js 22 (npm comes with it) and build again, or build "
            "with --target artifact, which does not need the library."
        )
    done = subprocess.run([npm, *args], cwd=sdk_dir, capture_output=True, text=True)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip()[-1500:]
        raise BuildError(f"`npm {' '.join(args)}` in {sdk_dir} failed:\n{tail}")


def sdk_bundle(sdk_dir: Path = SDK_DIR) -> tuple[bytes, str, dict[str, Any]]:
    """The Claude API library as one browser ES module: (its bytes, the licence texts, what is in it).

    Built by ``npm ci`` and ``npm run build`` in ``sdk_dir`` when it is missing, damaged or of another
    version than ``sdk_dir/package.json`` pins.
    """
    pinned = _pinned_sdk(sdk_dir)
    info = _bundle_info(sdk_dir)
    if info is None or info.get("sdk") != pinned:
        installed = sdk_dir / "node_modules" / "@anthropic-ai" / "sdk" / "package.json"
        try:
            current = json.loads(installed.read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError):
            current = None
        if current != pinned:
            _npm(sdk_dir, "ci")
        _npm(sdk_dir, "run", "build")
        info = _bundle_info(sdk_dir)
        if info is None or info.get("sdk") != pinned:
            raise BuildError(
                f"npm run build in {sdk_dir} did not leave a module of @anthropic-ai/sdk {pinned}"
            )
    dist = sdk_dir / "dist"
    return (
        (dist / str(info["module"])).read_bytes(),
        (dist / "THIRD-PARTY-LICENSES.txt").read_text(encoding="utf-8"),
        info,
    )


def _sdk_notice(info: dict[str, Any]) -> str:
    lines = [
        "",
        f"For the chat with your own API key: the official Anthropic TypeScript SDK (@anthropic-ai/sdk {info['sdk']})",
        f"- Apache License 2.0 - bundled unchanged, with the packages below, into {SITE_SDK} (esbuild",
        f"{info['esbuild']}). The page loads it only when you use the chat with an API key. Licence texts:",
        f"{SITE_SDK_LICENCES}.",
    ]
    lines += [
        f"  {package['name']} {package['version']} - {package['license']}" for package in info["packages"]
    ]
    return "\n".join(lines) + "\n"


def build(
    repo: Path,
    out: Path,
    runtime: Path = RUNTIME,
    *,
    target: str = "artifact",
    sdk_dir: Path = SDK_DIR,
) -> dict[str, int]:
    """Write the site to ``out`` (emptied first); returns the size of each file in bytes."""
    if target not in TARGETS:
        raise BuildError(f"unknown target {target!r}: use one of {', '.join(TARGETS)}")
    if not (repo / PACKAGE / "__init__.py").is_file():
        raise BuildError(
            f"{repo} is not a labmux source tree (it has no {PACKAGE.as_posix()}/__init__.py): name one with "
            "--repo or LABMUX_REPO"
        )
    # Everything that can fail for want of something outside the repository fails before anything is written.
    sdk = sdk_bundle(sdk_dir) if target == "web" else None
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    archives, notices = _runtime(runtime, out)
    if sdk is not None:
        notices += _sdk_notice(sdk[2])
    for name in STATIC_FILES:
        source = repo / STATIC / name
        if name.endswith((".html", ".js", ".css", ".svg")):
            text = _changed(name, source.read_text(encoding="utf-8"))
            if name == "index.html":
                for mark in ("@NOTICES@", "@KEY_CONTROLS@", "@KEY_DIALOG@", "@WEB_POLICY@"):
                    if text.count(mark) != 1:
                        raise BuildError(f"index.html: the place for {mark} is missing or repeated")
                text = text.replace("@WEB_POLICY@", WEB_POLICY if sdk is not None else "")
                text = text.replace("@KEY_CONTROLS@", KEY_CONTROLS if sdk is not None else "")
                text = text.replace("@KEY_DIALOG@", KEY_DIALOG if sdk is not None else "")
                text = text.replace("@NOTICES@", html.escape(notices))
            (out / name).write_text(text, encoding="utf-8")
    for name in OWN_FILES:
        text = (HERE / "page" / name).read_text(encoding="utf-8")
        if name == "bridge.js":
            if text.count(SDK_LINE) != 1:
                raise BuildError(f"bridge.js: expected exactly one line {SDK_LINE!r}")
            if sdk is not None:
                text = text.replace(SDK_LINE, f'const SDK_MODULE = "{SITE_SDK}"; // build.py --target web')
        (out / name).write_text(text, encoding="utf-8")
    if sdk is not None:
        (out / "vendor").mkdir()
        (out / SITE_SDK).write_bytes(sdk[0])
        (out / SITE_SDK_LICENCES).write_text(sdk[1], encoding="utf-8")
    (out / "THIRD-PARTY-NOTICES.txt").write_text(notices, encoding="utf-8")
    bundle = {
        "labmux_commit": _commit(repo),
        "labmux": _package_files(repo),
        "bridge": {"labmux_browser.py": (HERE / "page" / "labmux_browser.py").read_text(encoding="utf-8")},
        "bench": {"lab.yaml": (repo / BENCH).read_text(encoding="utf-8")},
    }
    (out / "python.json").write_text(json.dumps(bundle, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    # What the page downloads at start, largest first (pyodide.js and pyodide.asm.js are loaded as scripts).
    downloads = sorted(
        (
            (path.relative_to(out).as_posix(), path.stat().st_size)
            for path in out.rglob("*")
            if path.is_file()
            and (
                path.name == "python.json"
                or (path.parent.name in ("pyodide", "wasm") and path.suffix != ".js")
            )
        ),
        key=lambda item: (-item[1], item[0]),
    )
    manifest = {
        "pyodide": PYODIDE_VERSION,
        "packages": list(PACKAGES),
        "downloads": downloads,
        "archives": archives,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    sizes = {}
    for path in sorted(out.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() in ARCHIVES:
            raise BuildError(f"{path.name} is an archive; the site must not ship one")
        sizes[path.relative_to(out).as_posix()] = path.stat().st_size
    return sizes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="the labmux source tree (default: $LABMUX_REPO, else the repository that holds this folder)",
    )
    parser.add_argument("--target", choices=TARGETS, default="artifact", help="artifact (default) or web")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="where to write the site, emptied first (default: site/ here for artifact, site-web/ for web)",
    )
    parser.add_argument("--runtime", type=Path, default=RUNTIME, help="the folder with Pyodide's files")
    ns = parser.parse_args()
    repo = ns.repo if ns.repo is not None else default_repo()
    out = ns.out if ns.out is not None else default_out(ns.target)
    try:
        sizes = build(repo, out, ns.runtime, target=ns.target)
    except BuildError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return 1
    for name, size in sizes.items():
        print(f"{size:>10,}  {name}")
    print(f"{sum(sizes.values()):>10,}  total in {out} ({ns.target} target, labmux from {repo})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
