"""The build: what it ships, and that it stops loudly when a source is not what it expects."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import re
import shutil
import subprocess
import sys
import threading
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import build  # noqa: E402
import fetch_runtime  # noqa: E402
from viewer_like_server import SERVED  # noqa: E402

REPO = build.default_repo()


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, int]]:
    out = tmp_path_factory.mktemp("built") / "site"
    return out, build.build(REPO, out)


@pytest.fixture(scope="module")
def built_web(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, int]]:
    out = tmp_path_factory.mktemp("built-web") / "site"
    return out, build.build(REPO, out, target="web")


def test_the_site_ships_labmux_whole_and_nothing_the_viewer_would_not_serve(
    built: tuple[Path, dict[str, int]],
) -> None:
    out, sizes = built
    assert {name for name in sizes if "/" not in name} == {
        "index.html",
        "app.js",
        "dom.js",
        "sse.js",
        "markdown.js",
        "app.css",
        "favicon.svg",
        "bridge.js",
        "page.css",
        "python.json",
        "manifest.json",
        "THIRD-PARTY-NOTICES.txt",
    }
    assert {name for name in sizes if "/" in name and "/wasm/" not in name} == {
        "pyodide/pyodide.js",
        "pyodide/pyodide.asm.js",
        "pyodide/pyodide.asm.wasm",
        "pyodide/stdlib.json",
        "pyodide/packages.json",
    }
    assert not [name for name in sizes if name.endswith(build.ARCHIVES)]
    # Every file is of a kind the viewer serves (anything else would get 415 there), within its limits.
    assert not [name for name in sizes if Path(name).suffix not in SERVED]
    assert len(sizes) <= 256 and max(sizes.values()) < 32 * 2**20 and sum(sizes.values()) < 64 * 2**20
    bundle = json.loads((out / "python.json").read_text())
    package = {
        p.relative_to(REPO / "src").as_posix()
        for p in (REPO / "src/labmux").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }
    assert set(bundle["labmux"]) == package
    for path, text in bundle["labmux"].items():
        assert text == (REPO / "src" / path).read_text(encoding="utf-8"), path
    assert bundle["bench"]["lab.yaml"] == (REPO / "examples/demo/lab.yaml").read_text()
    # The commit it was built from, marked when what the page carries differs from that commit.
    assert re.fullmatch(r"[0-9a-f]{40}(\+dirty)?|unknown", bundle["labmux_commit"]), bundle["labmux_commit"]
    assert all((build.REPO_ROOT / path).exists() for path in build.CARRIED)
    assert set(bundle["bridge"]) == {"labmux_browser.py"}
    # The console's files differ from labmux's only by the listed replacements.
    for name in ("dom.js", "sse.js", "markdown.js", "app.css", "favicon.svg"):
        assert (out / name).read_bytes() == (REPO / build.STATIC / name).read_bytes()
    html = (out / "index.html").read_text()
    assert 'src="/' not in html and 'href="/' not in html
    assert html.index("bridge.js") < html.index('src="app.js"')
    # Nothing in the page's own files names another host to load from.
    for name in ("index.html", "bridge.js", "page.css"):
        assert "cdn.jsdelivr.net" not in (out / name).read_text(), name


def test_pyodides_own_files_are_shipped_unchanged(built: tuple[Path, dict[str, int]]) -> None:
    out, _ = built
    for name in ("pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm"):
        assert hashlib.sha256((out / "pyodide" / name).read_bytes()).hexdigest() == build.PYODIDE_CORE[name]


def _archive_from_site(out: Path, name: str) -> bytes:
    """Put one archive back together from what the site ships - what bridge.js does in the page."""
    if name == "python_stdlib.zip":
        stdlib = json.loads((out / "pyodide/stdlib.json").read_text(encoding="utf-8"))
        assert stdlib["name"] == name
        return build.assemble([(n, t.encode("utf-8")) for n, t in stdlib["files"]])
    packages = json.loads((out / "pyodide/packages.json").read_text(encoding="utf-8"))
    archive = next(a for a in packages["archives"] if a["name"] == name)
    entries = [(n, t.encode("utf-8")) for n, t in archive["files"]]
    entries += [(member, (out / "pyodide" / file).read_bytes()) for member, file, _size in archive["wasm"]]
    return build.assemble(entries)


def test_every_archive_can_be_put_back_together_with_its_original_content(
    built: tuple[Path, dict[str, int]],
) -> None:
    out, _ = built
    manifest = json.loads((out / "manifest.json").read_text())
    packages = json.loads((out / "pyodide/packages.json").read_text(encoding="utf-8"))
    lock = packages["lock"]
    original_lock = json.loads((build.RUNTIME / "pyodide-lock.json").read_text())
    assert lock["info"] == original_lock["info"]
    assert set(manifest["archives"]) == {"python_stdlib.zip"} | {
        entry["file_name"] for entry in lock["packages"].values()
    }
    for name in manifest["packages"]:
        assert name in lock["packages"], name
    for key, entry in lock["packages"].items():
        original = original_lock["packages"][key]
        assert {k: v for k, v in entry.items() if not k.startswith("sha256")} == {
            k: v for k, v in original.items() if k != "sha256"
        }
        assert entry["sha256_of_pyodides_archive"] == original["sha256"]
        assert entry["sha256"] == manifest["archives"][entry["file_name"]]["sha256"]
        for dependency in entry["depends"]:
            assert dependency.lower().replace("_", "-") in lock["packages"], (key, dependency)
    for name, expected in manifest["archives"].items():
        rebuilt = _archive_from_site(out, name)
        assert len(rebuilt) == expected["bytes"], name
        assert hashlib.sha256(rebuilt).hexdigest() == expected["sha256"], name
        # Python's own zip reader accepts it (checksums included), and it holds what Pyodide's archive holds,
        # byte for byte - except compiled byte-code, which Python makes again from the source beside it.
        with zipfile.ZipFile(io.BytesIO(rebuilt)) as mine, zipfile.ZipFile(build.RUNTIME / name) as theirs:
            assert mine.testzip() is None, name
            wanted = {
                i.filename for i in theirs.infolist() if not i.is_dir() and not i.filename.endswith(".pyc")
            }
            assert set(mine.namelist()) == wanted, name
            for member in wanted:
                assert mine.read(member) == theirs.read(member), (name, member)


def test_the_compiled_parts_are_webassembly_modules(built: tuple[Path, dict[str, int]]) -> None:
    out, sizes = built
    modules = [name for name in sizes if name.endswith(".wasm")]
    assert len(modules) == 7
    for name in modules:
        assert (out / name).read_bytes()[:8] == b"\x00asm\x01\x00\x00\x00", name


def test_the_manifest_lists_every_download_with_its_size(built: tuple[Path, dict[str, int]]) -> None:
    out, sizes = built
    manifest = json.loads((out / "manifest.json").read_text())
    listed = dict(manifest["downloads"])
    assert set(listed) == {
        name
        for name in sizes
        if name == "python.json" or (name.startswith("pyodide/") and not name.endswith(".js"))
    }
    for name, size in listed.items():
        assert sizes[name] == size, name
    assert manifest["pyodide"] == build.PYODIDE_VERSION
    assert tuple(manifest["packages"]) == build.PACKAGES
    bridge = (out / "bridge.js").read_text()
    assert json.dumps(list(build.PACKAGES)) in bridge  # the page asks Pyodide for the same list


def test_the_notices_name_what_the_page_carries(built: tuple[Path, dict[str, int]]) -> None:
    out, _ = built
    notices = (out / "THIRD-PARTY-NOTICES.txt").read_text()
    packages = json.loads((out / "pyodide/packages.json").read_text(encoding="utf-8"))
    for entry in packages["lock"]["packages"].values():
        if entry["package_type"] != "shared_library":
            assert f"{entry['name']} {entry['version']}" in notices
    for needed in (
        "Pyodide 0.29.0",
        "Mozilla Public License 2.0",
        "CPython 3.13",
        "OpenSSL 1.1.1w",
        "Apache License 2.0",
    ):
        assert needed in notices
    html = (out / "index.html").read_text()
    assert "Software in this page" in html and "OpenSSL Project" in html and "@NOTICES@" not in html


def test_assemble_writes_an_archive_any_zip_reader_accepts() -> None:
    entries = [
        ("a.txt", b"alpha"),
        ("dir/b.py", b""),
        ("dir/ü.txt", "grüße".encode()),
        ("big.bin", bytes(range(256)) * 300),
    ]
    data = build.assemble(entries)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == [name for name, _ in entries]
        for name, content in entries:
            assert archive.read(name) == content
            info = archive.getinfo(name)
            assert info.compress_type == zipfile.ZIP_STORED and info.date_time == (1980, 1, 1, 0, 0, 0)
    assert build.assemble(entries) == data  # the same bytes every time
    assert build.assemble([]) == b"PK\x05\x06" + bytes(18)


def test_a_runtime_file_that_is_not_the_expected_one_stops_the_build(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    shutil.copytree(build.RUNTIME, runtime)
    wheel = next(runtime.glob("six-*.whl"))
    wheel.write_bytes(wheel.read_bytes() + b"x")
    with pytest.raises(build.BuildError, match="is not the file expected"):
        build.build(REPO, tmp_path / "out", runtime)
    shutil.copy(next(build.RUNTIME.glob("six-*.whl")), wheel)
    (runtime / "pyodide.asm.wasm").unlink()
    with pytest.raises(build.BuildError, match="pyodide.asm.wasm is missing"):
        build.build(REPO, tmp_path / "out", runtime)


def test_a_moved_source_stops_the_build(tmp_path: Path) -> None:
    fake = tmp_path / "repo"
    shutil.copytree(REPO / "src/labmux/web/static", fake / build.STATIC)
    (fake / build.PACKAGE / "__init__.py").write_text("")
    (fake / build.BENCH).parent.mkdir(parents=True)
    shutil.copy(REPO / build.BENCH, fake / build.BENCH)
    app = fake / build.STATIC / "app.js"
    app.write_text(
        app.read_text().replace('const nameInput = $("signin-name");', 'const nameField = $("signin-name");')
    )
    with pytest.raises(build.BuildError, match="app.js: expected exactly one occurrence"):
        build.build(fake, tmp_path / "out")


# -- the two targets --------------------------------------------------------------------------------


def test_the_artifact_target_ships_no_claude_api_library_and_names_none(
    built: tuple[Path, dict[str, int]],
) -> None:
    out, sizes = built
    assert not [name for name in sizes if name.startswith("vendor/") or "anthropic-sdk" in name]
    for name in sizes:
        if name.endswith((".html", ".js", ".css", ".txt")) and not name.startswith("pyodide/"):
            text = (out / name).read_text(encoding="utf-8")
            assert "vendor/" not in text and "anthropic-sdk" not in text, name
    html = (out / "index.html").read_text()
    assert "page-key-dialog" not in html and "page-key-button" not in html and 'id="page-model"' not in html
    assert build.VIEWER_NOTE in html  # shown inside a viewer
    assert "Content-Security-Policy" not in html  # the viewer sets its own
    assert build.SDK_LINE in (out / "bridge.js").read_text()  # the library's name left empty


def test_the_web_target_ships_the_library_with_its_licences(built_web: tuple[Path, dict[str, int]]) -> None:
    out, sizes = built_web
    info = json.loads((ROOT / "sdk/dist/bundle.json").read_text())
    pinned = json.loads((ROOT / "sdk/package.json").read_text())
    assert info["sdk"] == pinned["dependencies"]["@anthropic-ai/sdk"]
    assert info["esbuild"] == pinned["devDependencies"]["esbuild"]
    module = (out / build.SITE_SDK).read_bytes()
    assert hashlib.sha256(module).hexdigest() == info["sha256"]
    assert module.decode("utf-8").count("\nexport {") == 1  # one ES module
    licences = (out / build.SITE_SDK_LICENCES).read_text()
    for package in info["packages"]:
        assert f"{package['name']} {package['version']}" in licences
    assert "Apache License" in licences and "@anthropic-ai/sdk " + info["sdk"] in licences
    notices = (out / "THIRD-PARTY-NOTICES.txt").read_text()
    assert f"@anthropic-ai/sdk {info['sdk']}" in notices and build.SITE_SDK in notices
    html = (out / "index.html").read_text()
    assert "page-key-dialog" in html and "page-key-button" in html and "Remember in this browser" in html
    assert "<form" not in html.split("page-key-dialog", 1)[1].split("</dialog>", 1)[0]
    # Its own content security policy, first in <head>: everything loaded from its own address, connections to it
    # and to the Claude API only (tests/test_page_key.py checks that Chromium enforces it).
    head = html.split("<head>", 1)[1]
    assert head.lstrip().startswith('<meta charset="utf-8">\n' + build.WEB_POLICY)
    assert html.count("Content-Security-Policy") == 1
    directives = dict(part.strip().split(" ", 1) for part in build.WEB_CSP.split(";"))
    assert directives["default-src"] == "'self'"
    assert directives["connect-src"] == "'self' blob: https://api.anthropic.com"
    assert directives["object-src"] == "'none'" and directives["form-action"] == "'none'"
    # Every directive that names addresses names only the page's own and, for connections, the Claude API.
    assert not [d for d, v in directives.items() if "https:" in v.replace("https://api.anthropic.com", "")]
    assert not [d for d, v in directives.items() if d != "connect-src" and "api.anthropic.com" in v]
    assert 'id="page-key-origin"' in html and "where other pages at that address could read it" in html
    bridge = (out / "bridge.js").read_text()
    assert f'const SDK_MODULE = "{build.SITE_SDK}";' in bridge and build.SDK_LINE not in bridge
    # Nothing but the library itself is added: the rest is the artifact build's.
    assert {name for name in sizes if not name.startswith("vendor/")} >= {
        "index.html",
        "bridge.js",
        "python.json",
    }
    manifest = json.loads((out / "manifest.json").read_text())
    assert not [path for path, _ in manifest["downloads"] if "vendor/" in path]  # not downloaded at start


def test_the_web_target_without_node_says_so_plainly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    shutil.copy(ROOT / "sdk/package.json", sdk / "package.json")
    monkeypatch.setattr(build.shutil, "which", lambda name: None)
    with pytest.raises(build.BuildError, match="node or npm was not found on PATH"):
        build.build(REPO, tmp_path / "out", target="web", sdk_dir=sdk)
    assert not (tmp_path / "out").exists()  # nothing written


def test_an_unknown_target_is_refused(tmp_path: Path) -> None:
    with pytest.raises(build.BuildError, match="unknown target"):
        build.build(REPO, tmp_path / "out", target="website")


def test_the_repository_is_the_one_that_holds_this_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LABMUX_REPO", raising=False)
    assert build.default_repo() == build.REPO_ROOT == ROOT.parent.parent
    assert (build.REPO_ROOT / "src/labmux/__init__.py").is_file() and (
        build.REPO_ROOT / "examples/browser"
    ) == ROOT
    # LABMUX_REPO (and --repo) name another tree.
    monkeypatch.setenv("LABMUX_REPO", "/somewhere/labmux")
    assert build.default_repo() == Path("/somewhere/labmux")


def test_a_folder_that_is_not_a_labmux_tree_is_refused(tmp_path: Path) -> None:
    with pytest.raises(build.BuildError, match="is not a labmux source tree"):
        build.build(tmp_path, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_each_target_has_its_own_default_folder() -> None:
    assert build.default_out("artifact") == ROOT / "site" and build.default_out("web") == ROOT / "site-web"


# -- the runtime download ---------------------------------------------------------------------------


def test_fetch_runtime_checks_every_file_and_skips_what_is_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against a local server holding the files of runtime/ (the real CDN is not asked here)."""
    asked: list[str] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, directory=str(build.RUNTIME), **kwargs)  # type: ignore[arg-type]

        def do_GET(self) -> None:
            asked.append(self.path)
            super().do_GET()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(fetch_runtime, "BASE", f"http://127.0.0.1:{server.server_address[1]}/")
    try:
        target = tmp_path / "runtime"
        done = fetch_runtime.fetch(target)
        lock = json.loads((build.RUNTIME / "pyodide-lock.json").read_text())
        wanted = list(build.PYODIDE_CORE) + [e["file_name"] for e in build.needed_packages(lock).values()]
        assert [name for name, _ in done] == wanted
        assert {what for _, what in done} == {"downloaded"}
        for name in wanted:
            assert (target / name).read_bytes() == (build.RUNTIME / name).read_bytes(), name
        # Again: nothing downloaded; a damaged file is replaced.
        asked.clear()
        (target / "pyodide.js").write_bytes(b"damaged")
        done = fetch_runtime.fetch(target)
        assert asked == ["/pyodide.js"]
        assert dict(done)["pyodide.js"] == "downloaded" and dict(done)["pyodide.asm.wasm"] == "kept"
        # A file that is not the expected one is not kept.
        monkeypatch.setitem(build.PYODIDE_CORE, "pyodide.js", "0" * 64)
        (target / "pyodide.js").unlink()
        with pytest.raises(fetch_runtime.FetchError, match="is not the file expected"):
            fetch_runtime.fetch(target)
        assert not (target / "pyodide.js").exists()
    finally:
        server.shutdown()
        server.server_close()


#: What this folder's source is (README "Layout"); everything else in it must be ignored by git.
SOURCE = {".gitignore", "README.md", "build.py", "page", "sdk", "tools", "tests"}
SDK_SOURCE = {
    "sdk/.gitignore",
    "sdk/.npmrc",
    "sdk/bundle.mjs",
    "sdk/entry.js",
    "sdk/package-lock.json",
    "sdk/package.json",
}
#: No source file is near this size (the largest, page/bridge.js, is under 100 KB): a larger one is a built or
#: downloaded file that .gitignore lets through.
LARGEST = 300 * 1024
HERE_IN_REPO = "examples/browser"


def _git(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    if not (build.REPO_ROOT / ".git").exists():
        pytest.skip("not inside a git checkout of the repository")
    try:
        return subprocess.run(
            ["git", *args], cwd=build.REPO_ROOT, input=stdin, capture_output=True, text=True, check=False
        )
    except OSError as exc:
        pytest.skip(f"git cannot be run here: {exc}")


def test_git_would_commit_the_source_and_nothing_else() -> None:
    """What git would commit here - files it tracks, and new files it does not ignore - is the source: no built
    site, download, cache or working folder, and no file larger than a source file can be."""
    done = _git("ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", HERE_IN_REPO)
    assert done.returncode == 0, done.stderr
    files = [
        Path(name).relative_to(HERE_IN_REPO)
        for name in done.stdout.split("\0")
        if name and (build.REPO_ROOT / name).exists()  # a tracked file deleted from the working tree is gone
    ]
    assert {"build.py", "README.md", "page/bridge.js", "sdk/package-lock.json"} <= {
        f.as_posix() for f in files
    }
    stray = sorted(f.as_posix() for f in files if f.parts[0] not in SOURCE)
    assert stray == [], f"not source, and not ignored by git: {stray}"
    sdk = {f.as_posix() for f in files if f.parts[0] == "sdk"}
    assert sdk <= SDK_SOURCE, f"in sdk/, not source and not ignored by git: {sorted(sdk - SDK_SOURCE)}"
    caches = [f.as_posix() for f in files if "__pycache__" in f.parts or f.suffix in (".pyc", ".pyo")]
    assert caches == []
    large = [
        f"{f.as_posix()} ({(ROOT / f).stat().st_size:,} bytes)"
        for f in files
        if (ROOT / f).stat().st_size > LARGEST
    ]
    assert large == [], f"too large for a source file, and not ignored by git: {large}"


def test_the_readme_lists_each_tool_and_the_source_names_no_machine_of_its_own() -> None:
    """The README's layout table names exactly the files in tools/; no source file here carries an absolute path
    of the machine it was written on (a tool that runs only there has no place in the published source)."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    listed = set(re.findall(r"^\| `tools/([^`]+)` \|", readme, re.MULTILINE))
    present = {p.name for p in (ROOT / "tools").iterdir() if p.is_file() and p.suffix in (".py", ".js")}
    assert listed == present
    # (Pyodide's own home folder, in its file system inside the page, is not a machine's.)
    machine = re.compile(r"(?<![\w.])/(?:opt|root|usr/local|home(?!/pyodide/)|mnt|tmp/claude)/[\w.-]")
    found = [
        f"{path.relative_to(ROOT).as_posix()}: {match.group(0)}"
        for folder in ("page", "tools", "tests", "sdk")
        for path in sorted((ROOT / folder).rglob("*"))
        if path.is_file()
        and path.suffix in (".py", ".js", ".mjs", ".json", ".md", ".css")
        and not {"node_modules", "dist", "__pycache__"} & set(path.parts)
        for match in machine.finditer(path.read_text(encoding="utf-8", errors="replace"))
    ]
    found += [
        f"build.py or README.md: {m.group(0)}"
        for m in machine.finditer(readme + (ROOT / "build.py").read_text())
    ]
    assert found == []


def test_git_ignores_what_is_built_downloaded_or_cached_here() -> None:
    """Also when they do not exist yet: the built sites, Pyodide's files, what npm installs and builds."""
    generated = [
        "site/index.html",
        "site-web/vendor/anthropic-sdk.js",
        "site-elsewhere/index.html",
        "runtime/pyodide-0.29.0/pyodide.asm.wasm",
        "sdk/node_modules/@anthropic-ai/sdk/package.json",
        "sdk/dist/anthropic-sdk.js",
        "sdk-research/notes.txt",
        "tests/__pycache__/test_build.cpython-313.pyc",
        ".pytest_cache/README.md",
        "scratch/out.png",
        "review-1/notes.md",
    ]
    done = _git("check-ignore", "--stdin", stdin="\n".join(f"{HERE_IN_REPO}/{name}" for name in generated))
    assert done.returncode in (0, 1), done.stderr
    ignored = set(done.stdout.split())
    assert [name for name in generated if f"{HERE_IN_REPO}/{name}" not in ignored] == []
    source = ["build.py", "README.md", "page/bridge.js", "sdk/package-lock.json", "tools/fetch_runtime.py"]
    done = _git(
        "check-ignore", "--no-index", "--stdin", stdin="\n".join(f"{HERE_IN_REPO}/{name}" for name in source)
    )
    assert done.stdout.split() == []


def _rules(gitignore: Path) -> list[str]:
    lines = gitignore.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def test_the_source_distribution_leaves_out_what_git_ignores_here() -> None:
    """hatch, which builds labmux's source distribution, reads only the top-level .gitignore: pyproject.toml
    repeats this folder's rules, or an sdist built after a build of the page would carry tens of MB of it."""
    with (build.REPO_ROOT / "pyproject.toml").open("rb") as handle:
        sdist = tomllib.load(handle)["tool"]["hatch"]["build"]["targets"]["sdist"]
    exclude = set(sdist.get("exclude", []))
    read_by_hatch = set(_rules(build.REPO_ROOT / ".gitignore"))  # rules without a slash inside hold anywhere
    missing = [
        f"{folder}/{rule}"
        for folder, gitignore in (
            (HERE_IN_REPO, ROOT / ".gitignore"),
            (f"{HERE_IN_REPO}/sdk", ROOT / "sdk" / ".gitignore"),
        )
        for rule in _rules(gitignore)
        if rule not in read_by_hatch and f"{folder}/{rule}" not in exclude
    ]
    assert missing == [], f"add to [tool.hatch.build.targets.sdist] exclude in pyproject.toml: {missing}"
