#!/usr/bin/env python3
"""Mentor: the deterministic half of the /mentor docs pipeline. Stdlib only.

Usage:
  mentor.py net    ROOT --docs DIR [--source-root DIR] [--include GLOB]... [--exclude GLOB]... [--no-tests]
  mentor.py edge   DIR SRC DST [--note TEXT]        add a relation the parser cannot see
  mentor.py struct ROOT --docs DIR [--lang en|cs] [--force]
  mentor.py status DIR [--state STATE] [--under PATH] [--root ROOT] [--json]
  mentor.py lint   DIR [SOURCE...] [--batch FILE] [--under PATH] [--state S]  check pages against their state
  mentor.py ignore DIR [--root ROOT]               .git/info/exclude lines for what mentor wrote
  mentor.py show   DIR SOURCE...                    neighbours of a file with their summaries
  mentor.py set    DIR STATE PAGE_OR_SOURCE... [--root ROOT]
  mentor.py link   ROOT --docs DIR [--lang en|cs]
  mentor.py check  DIR

net     scans ROOT (git-tracked + untracked-not-ignored files) and writes DIR/.mentor/graph.json:
        for every source file what it imports and what uses it. Parsers: TS/JS (+ tsconfig paths),
        Go (go.mod), Python, C# (namespace + type references). Other files only via --include.
        Globs are fnmatch on the path relative to ROOT; "*" also crosses "/".
edge    stores a manual edge in DIR/.mentor/edges.json; net merges it as "inferred".
        --source-root makes page paths relative to that folder (DIR/<path under it>.md); files outside
        it go under DIR/_repo/. The choice is stored in graph.json.
struct  creates one stub page per source file (DIR/<path>.md). If the source root changed, it first moves
        the existing pages and folder indexes and rewrites the relative links in them. Existing pages are never
        rewritten (only their frontmatter), unless --force. A page whose source changed goes back
        to STUB with its text kept; pages whose source is gone are reported, not deleted.
status  counts and lists pages by state (stale = source changed since the last `set`).
set     moves pages to STATE and stamps the current source hash.
link    rewrites only the <!-- mentor:links --> block of each page, writes the generated block of
        the folder README.md indexes and the root README.md, moves WRITTEN pages to LINKED, then checks.
check   reports broken relative Markdown links in DIR. Exit code 1 if any.
lint    checks that each page has what its state promises (ANALYZED: summary, crawl level, overview;
        CRAWLED: crawl notes, with line numbers for deep; WRITTEN/LINKED: usage, implementation,
        working links). Prints one line per failing page; exit code 1 if any. The escalation trigger.

States, in order: STUB ANALYZED CRAWLED WRITTEN LINKED.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

STATES = ["STUB", "ANALYZED", "CRAWLED", "WRITTEN", "LINKED"]
LANGS = {
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".vue": "vue", ".svelte": "svelte", ".go": "go", ".py": "python", ".cs": "csharp",
}
JS_FAMILY = {"typescript", "javascript", "vue", "svelte"}
DEFAULT_EXCLUDE = [
    "*node_modules/*", "*vendor/*", "*dist/*", "*build/*", "*/bin/*", "*/obj/*", "bin/*", "obj/*",
    "*.next/*", "*coverage/*", "*__pycache__/*", "*.min.js", "*.d.ts", "*.generated.*",
    "*.g.cs", "*.Designer.cs", "*.pb.go", "*_gen.go",
]
TEST_RE = re.compile(r"(^|/)(__tests__|tests?|spec)/|[._-](test|spec)\.\w+$|_test\.go$|(^|/)test_\w+\.py$|Tests?\.cs$")
JS_EXT = [".ts", ".tsx", ".mts", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".d.ts"]
MARK_START, MARK_END = "<!-- mentor:links:start -->", "<!-- mentor:links:end -->"
FM_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
HEADINGS = {
    "en": {"overview": "Overview", "usage": "Usage", "impl": "Implementation", "see": "See also",
           "uses": "Uses", "used_by": "Used by", "external": "External", "assets": "Assets",
           "source": "source", "folders": "Folders", "files": "Files", "entry": "Entry points",
           "hubs": "Most used", "modules": "Modules", "nav": "How to navigate",
           "nav_text": "Every source file has a page at `<path>.md` with what it does, how to use it and how it works. "
                       "The **{uses}** / **{used_by}** lists at the top of each page walk the dependency graph; "
                       "each folder has a `README.md` index like this one."},
    "cs": {"overview": "Přehled", "usage": "Použití", "impl": "Implementace", "see": "Viz také",
           "uses": "Používá", "used_by": "Používán v", "external": "Externí", "assets": "Soubory",
           "source": "zdroj", "folders": "Složky", "files": "Soubory", "entry": "Vstupní body",
           "hubs": "Nejpoužívanější", "modules": "Moduly", "nav": "Jak se v dokumentaci pohybovat",
           "nav_text": "Každý zdrojový soubor má stránku `<cesta>.md`: co dělá, jak se používá a jak funguje. "
                       "Seznamy **{uses}** / **{used_by}** nahoře na stránce vedou po grafu závislostí; "
                       "každá složka má rejstřík `README.md`, jako je tento."},
}


# ---------- helpers ----------

def die(msg):
    sys.exit(f"mentor: {msg}")


def sha(path):
    return hashlib.sha1(Path(path).read_bytes()).hexdigest()[:12]


def matches(path, globs):
    return any(fnmatch.fnmatch(path, g) for g in globs)


def list_files(root):
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z"],
                             capture_output=True, check=True).stdout.decode("utf-8", "replace")
        files = [p for p in out.split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        skip = {".git", "node_modules", "vendor", "dist", "build", "bin", "obj", "__pycache__", ".venv", "venv"}
        files = []
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in skip and not x.startswith(".")]
            rel = os.path.relpath(d, root)
            files += [posixpath.normpath(posixpath.join(rel.replace(os.sep, "/"), n)) for n in names]
    return sorted(f for f in files if (Path(root) / f).is_file())


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def frontmatter(text):
    m = FM_RE.match(text)
    if not m:
        return None, text
    fm = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.partition(":")
        if sep and not line.startswith((" ", "\t")):
            v = v.strip()
            if v.startswith('"'):
                try:
                    v = json.loads(v)
                except ValueError:
                    v = v.strip('"')
            fm[k.strip()] = v
    return fm, text[m.end():]


def set_fm(text, **values):
    m = FM_RE.match(text)
    body = m.group(1) if m else ""
    for k, v in values.items():
        line = f"{k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, str) and v and not re.fullmatch(r'[\w./@+-]+', v) else v}"
        if re.search(rf"^{re.escape(k)}:.*$", body, re.M):
            body = re.sub(rf"^{re.escape(k)}:.*$", lambda _: line, body, count=1, flags=re.M)
        else:
            body = body + ("\n" if body else "") + line
    rest = text[m.end():] if m else text
    return f"---\n{body}\n---\n{rest}"


_LAYOUT = {}


def source_root(docs):
    """Repo-relative folder the page paths are relative to ("" = repo root); stored in graph.json."""
    key = str(Path(docs).resolve())
    if key not in _LAYOUT:
        g = Path(docs) / ".mentor" / "graph.json"
        _LAYOUT[key] = (json.loads(read(g)).get("source_root", "") if g.is_file() else "")
    return _LAYOUT[key]


def rel_for(sr, path):
    """Docs-relative location of a repo path (file or folder) for source root `sr`."""
    if not sr:
        return path
    if path == sr:
        return ""
    if path.startswith(sr + "/"):
        return path[len(sr) + 1:]
    return posixpath.join("_repo", path) if path else "_repo"


def page_of(docs, src):
    return Path(docs) / (rel_for(source_root(docs), src) + ".md")


def rel_link(from_page, to_page):
    return posixpath.relpath(Path(to_page).as_posix(), Path(from_page).parent.as_posix())


def pages(docs):
    for p in sorted(Path(docs).rglob("*.md")):
        if ".mentor" in p.parts:
            continue
        fm, _ = frontmatter(read(p))
        if fm and fm.get("source"):
            yield p, fm


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------- parsers ----------

def strip_jsonc(text):
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True; out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def load_tsconfig(root, rel, seen=None):
    """Return [(baseDir, {pattern: [targets]})] from a tsconfig and its extends/references."""
    seen = seen or set()
    if rel in seen or not (Path(root) / rel).is_file():
        return []
    seen.add(rel)
    try:
        cfg = json.loads(strip_jsonc(read(Path(root) / rel)))
    except ValueError:
        return []
    d = posixpath.dirname(rel)
    res = []
    co = cfg.get("compilerOptions") or {}
    base = posixpath.normpath(posixpath.join(d, co["baseUrl"])) if co.get("baseUrl") else None
    if co.get("paths") or base:
        res.append((base or d, co.get("paths") or {}, base is not None))
    ext = cfg.get("extends")
    for e in ([ext] if isinstance(ext, str) else ext or []):
        if e.startswith("."):
            e = posixpath.normpath(posixpath.join(d, e))
            res += load_tsconfig(root, e if e.endswith(".json") else e + ".json", seen)
    for ref in cfg.get("references") or []:
        p = posixpath.normpath(posixpath.join(d, ref.get("path", "")))
        res += load_tsconfig(root, p if p.endswith(".json") else posixpath.join(p, "tsconfig.json"), seen)
    return res


JS_IMPORT = re.compile(
    r"""(?:\bimport\s+(?:type\s+)?(?:[\w*{}\s,$]+?\s+from\s+)?"""
    r"""|\bexport\s+(?:type\s+)?(?:\*(?:\s+as\s+\w+)?|\{[^}]*\})\s+from\s+"""
    r"""|\brequire\s*\(\s*|\bimport\s*\(\s*)['"]([^'"\n]+)['"]""")


class Ctx:
    def __init__(self, root, files):
        self.root, self.files, self.fileset = root, files, set(files)
        self.tsconfigs = {}
        for f in files:
            if re.fullmatch(r"(.*/)?[tj]sconfig(\.\w+)?\.json", f):
                d = posixpath.dirname(f)
                if posixpath.basename(f) in ("tsconfig.json", "jsconfig.json") or d not in self.tsconfigs:
                    self.tsconfigs[d] = load_tsconfig(root, f)
        self.rx = {}
        self.gomods = []
        for f in files:
            if posixpath.basename(f) == "go.mod":
                m = re.search(r"^module\s+(\S+)", read(Path(root) / f), re.M)
                if m:
                    self.gomods.append((m.group(1), posixpath.dirname(f)))
        self.gomods.sort(key=lambda x: -len(x[0]))
        self.godirs = {}
        for f in files:
            if f.endswith(".go") and not f.endswith("_test.go"):
                self.godirs.setdefault(posixpath.dirname(f), []).append(f)
        self.pyroots = ["", "src"]
        for f in files:
            if posixpath.basename(f) in ("pyproject.toml", "setup.py", "setup.cfg"):
                d = posixpath.dirname(f)
                self.pyroots += [d, posixpath.join(d, "src")]

    def ts_paths(self, f):
        d = posixpath.dirname(f)
        while True:
            if d in self.tsconfigs:
                return self.tsconfigs[d]
            if not d:
                return []
            d = posixpath.dirname(d)

    def try_js(self, base):
        base = posixpath.normpath(base)
        cands = [base] + [base + e for e in JS_EXT] + [posixpath.join(base, "index" + e) for e in JS_EXT]
        m = re.fullmatch(r"(.*)\.(m|c)?js", base)
        if m:
            cands += [m.group(1) + e for e in (".ts", ".tsx", ".mts", ".cts")]
        return next((c for c in cands if c in self.fileset), None)


def resolve_js(ctx, f, spec):
    spec = spec.split("?")[0]
    if spec.startswith("."):
        hit = ctx.try_js(posixpath.join(posixpath.dirname(f), spec))
        return ("file", hit) if hit else ("unresolved", spec)
    for base, paths, has_base in ctx.ts_paths(f):
        for pat, targets in paths.items():
            pre, star, suf = pat.partition("*")
            if (star and spec.startswith(pre) and spec.endswith(suf) and len(spec) >= len(pre) + len(suf)) or (not star and spec == pat):
                mid = spec[len(pre):len(spec) - len(suf)] if star else ""
                for t in targets:
                    hit = ctx.try_js(posixpath.join(base, t.replace("*", mid)))
                    if hit:
                        return ("file", hit)
        if has_base:
            hit = ctx.try_js(posixpath.join(base, spec))
            if hit:
                return ("file", hit)
    parts = spec.split("/")
    return ("external", "/".join(parts[:2]) if spec.startswith("@") else parts[0])


JS_REEXPORT = re.compile(r"""\bexport\s+(?:type\s+)?(\*(?:\s+as\s+(\w+))?|\{([^}]*)\})\s+from\s+['"]([^'"\n]+)['"]""")
JS_CLAUSE = re.compile(r"""\bimport\s+(?:type\s+)?([\w*{}\s,$]+?)\s+from\s+['"]([^'"\n]+)['"]""")


def reexports(ctx, f):
    """Barrel map of a JS/TS file: ({exported name: file}, [files re-exported with *])."""
    if f not in ctx.rx:
        named, stars = {}, []
        ctx.rx[f] = (named, stars)
        for m in JS_REEXPORT.finditer(read(Path(ctx.root) / f)):
            kind, tgt = resolve_js(ctx, f, m.group(4))
            if kind != "file":
                continue
            if m.group(3) is not None:
                for part in m.group(3).split(","):
                    bits = part.replace("type ", "").split(" as ")
                    if bits[0].strip():
                        named[bits[-1].strip()] = (tgt, bits[0].strip())
            elif m.group(2):
                named[m.group(2)] = (tgt, None)
            else:
                stars.append(tgt)
    return ctx.rx[f]


def defining_file(ctx, f, name, seen=None):
    """Follow re-exports from barrel f to the file that defines `name`."""
    seen = seen or set()
    if f in seen:
        return None
    seen.add(f)
    named, stars = reexports(ctx, f)
    if name in named:
        tgt, orig = named[name]
        if orig and orig != "default":
            return defining_file(ctx, tgt, orig, seen) or tgt
        return tgt
    for s in stars:
        text = read(Path(ctx.root) / s)
        if re.search(rf"\bexport\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?(?:const|let|var|function\*?|class|abstract\s+class|type|interface|enum)\s+{re.escape(name)}\b", text) \
                or re.search(rf"\bexport\s*\{{[^}}]*\b{re.escape(name)}\b[^}}]*\}}(?!\s*from)", text):
            return s
        hit = defining_file(ctx, s, name, seen)
        if hit:
            return hit
    return None


def js_imports(ctx, f, text):
    out = [resolve_js(ctx, f, spec) for spec in JS_IMPORT.findall(text)]
    # imports through a barrel also point at the file that defines each imported name
    for clause, spec in JS_CLAUSE.findall(text):
        kind, barrel = resolve_js(ctx, f, spec)
        if kind != "file" or not any(reexports(ctx, barrel)):
            continue
        names = re.search(r"\{([^}]*)\}", clause)
        for part in (names.group(1).split(",") if names else []):
            name = part.replace("type ", "").split(" as ")[0].strip()
            hit = defining_file(ctx, barrel, name) if name else None
            if hit and hit != f:
                out.append(("file", hit))
    return out


def go_imports(ctx, f, text):
    specs = []
    for block in re.findall(r"^import\s*\((.*?)\)", text, re.S | re.M):
        specs += re.findall(r'"([^"]+)"', block)
    specs += re.findall(r'^import\s+(?:[\w.]+\s+)?"([^"]+)"', text, re.M)
    out = []
    for s in specs:
        for mod, d in ctx.gomods:
            if s == mod or s.startswith(mod + "/"):
                pkg = posixpath.normpath(posixpath.join(d, s[len(mod):].lstrip("/")))
                files = ctx.godirs.get("" if pkg == "." else pkg)
                out += [("file", x) for x in files] if files else [("unresolved", s)]
                break
        else:
            out.append(("external", s))
    return out


def py_imports(ctx, f, text):
    mods = []
    for m in re.finditer(r"^\s*from\s+(\.*[\w.]*)\s+import\s+(\([^)]*\)|[^\n#]+)", text, re.M):
        names = [n.split(" as ")[0].strip() for n in m.group(2).strip("()").replace("\n", " ").split(",")]
        mods.append((m.group(1), [n for n in names if n and n != "*"]))
    for m in re.finditer(r"^\s*import\s+([\w.]+(?:\s+as\s+\w+)?(?:\s*,\s*[\w.]+(?:\s+as\s+\w+)?)*)", text, re.M):
        mods += [(x.split(" as ")[0].strip(), []) for x in m.group(1).split(",")]

    def find(base):
        for c in (base + ".py", posixpath.join(base, "__init__.py")):
            if c in ctx.fileset:
                return c
        return None

    out = []
    for mod, names in mods:
        dots = len(mod) - len(mod.lstrip("."))
        parts = [p for p in mod.lstrip(".").split(".") if p]
        if dots:
            d = posixpath.dirname(f)
            for _ in range(dots - 1):
                d = posixpath.dirname(d)
            roots = [d]
        else:
            roots = ctx.pyroots
        found = []
        for r in roots:
            base = posixpath.normpath(posixpath.join(r, *parts)) if parts else (r or ".")
            subs = [find(posixpath.join(base, n)) for n in names]
            found = [s for s in subs if s]
            if len(found) < len(names) or not names:
                pkg = find(base)
                if pkg:
                    found.append(pkg)
            if found:
                break
        if found:
            out += [("file", x) for x in found]
        elif dots:
            out.append(("unresolved", mod))
        else:
            out.append(("external", parts[0] if parts else mod))
    return out


CS_TYPE = re.compile(r"\b(?:class|interface|struct|enum|record|delegate\s+[\w<>\[\],.?]+)\s+(?:class\s+|struct\s+)?([A-Z]\w*)")
CS_NOISE = re.compile(r'//[^\n]*|/\*.*?\*/|@"(?:[^"]|"")*"|"(?:\\.|[^"\\\n])*"', re.S)


def cs_prepare(ctx, texts):
    ctx.cs = {}
    ctx.cs_types = {}
    for f, text in texts.items():
        clean = CS_NOISE.sub(" ", text)
        nss = re.findall(r"^\s*namespace\s+([\w.]+)", clean, re.M) or [""]
        usings = re.findall(r"^\s*(?:global\s+)?using\s+(?:static\s+)?([\w.]+)\s*;", clean, re.M)
        usings += re.findall(r"^\s*(?:global\s+)?using\s+\w+\s*=\s*([\w.]+)", clean, re.M)
        types = set(CS_TYPE.findall(clean))
        ctx.cs[f] = (nss, usings, set(re.findall(r"\b[A-Z]\w*\b", clean)))
        for t in types:
            for ns in nss:
                ctx.cs_types.setdefault((ns, t), []).append(f)
    ctx.cs_ns = {ns for ns, _ in ctx.cs_types}


def cs_imports(ctx, f, _text):
    nss, usings, idents = ctx.cs[f]
    visible = set(usings)
    for ns in nss:
        parts = ns.split(".")
        visible |= {".".join(parts[:i]) for i in range(len(parts) + 1)}
    out = []
    for ns in visible:
        for t in idents:
            for target in ctx.cs_types.get((ns, t), []):
                if target != f:
                    out.append(("file", target))
    for u in usings:
        if not any(n == u or n.startswith(u + ".") for n in ctx.cs_ns):
            out.append(("external", u.split(".")[0]))
    return out


PARSERS = {"go": go_imports, "python": py_imports, "csharp": cs_imports}


# ---------- commands ----------

def cmd_net(a):
    root = Path(a.root).resolve()
    docs = Path(a.docs).resolve()
    all_files = list_files(root)
    try:
        docs_rel = docs.relative_to(root).as_posix() + "/"
    except ValueError:
        docs_rel = None
    exclude = DEFAULT_EXCLUDE + (a.exclude or [])
    sources = []
    for f in all_files:
        if docs_rel and f.startswith(docs_rel):
            continue
        ext = posixpath.splitext(f)[1]
        if a.include and matches(f, a.include):
            sources.append(f)
        elif ext in LANGS and not matches(f, exclude) and not (a.no_tests and TEST_RE.search(f)):
            sources.append(f)
    ctx = Ctx(root, all_files)
    texts = {f: read(root / f) for f in sources}
    cs_prepare(ctx, {f: t for f, t in texts.items() if f.endswith(".cs")})
    nodes = {}
    for f in sources:
        lang = LANGS.get(posixpath.splitext(f)[1], "other")
        parser = js_imports if lang in JS_FAMILY else PARSERS.get(lang)
        found = parser(ctx, f, texts[f]) if parser else []
        node = {"lang": lang, "test": bool(TEST_RE.search(f)),
                "barrel": lang in JS_FAMILY and any(reexports(ctx, f)) and not re.search(
                    r"^\s*(export\s+)?(default\s+)?(function|class|const|let)\b", texts[f], re.M),
                "hash": sha(root / f), "imports": [], "assets": [], "external": [],
                "unresolved": [], "inferred": [], "used_by": []}
        for kind, val in found:
            if kind == "file":
                key = "imports" if val in texts else "assets"
                if val != f and val not in node[key]:
                    node[key].append(val)
            elif val not in node[kind]:
                node[kind].append(val)
        for k in ("imports", "assets", "external", "unresolved"):
            node[k].sort()
        nodes[f] = node
    edges_file = docs / ".mentor" / "edges.json"
    manual = json.loads(read(edges_file) or "[]")
    for e in manual:
        if e["src"] in nodes and e["dst"] in nodes and e["dst"] not in nodes[e["src"]]["imports"]:
            nodes[e["src"]]["inferred"].append({"dst": e["dst"], "note": e.get("note", "")})
    for f, n in nodes.items():
        for dst in n["imports"] + [i["dst"] for i in n["inferred"]]:
            if f not in nodes[dst]["used_by"]:
                nodes[dst]["used_by"].append(f)
    for n in nodes.values():
        n["used_by"].sort()
    sr = (a.source_root or "").strip("/")
    if sr and not (root / sr).is_dir():
        die(f"--source-root {sr}: no such folder in {root}")
    graph = {"version": 1, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "source_root": sr, "files": nodes}
    _LAYOUT.pop(str(docs), None)
    write(docs / ".mentor" / "graph.json", json.dumps(graph, indent=1, ensure_ascii=False))
    by_lang = {}
    for n in nodes.values():
        by_lang[n["lang"]] = by_lang.get(n["lang"], 0) + 1
    edges = sum(len(n["imports"]) for n in nodes.values())
    unresolved = sum(len(n["unresolved"]) for n in nodes.values())
    isolated = [f for f, n in nodes.items() if not n["imports"] and not n["used_by"]]
    print(f"files {len(nodes)}  tests {sum(1 for n in nodes.values() if n['test'])}  ({', '.join(f'{k} {v}' for k, v in sorted(by_lang.items()))})")
    print(f"edges {edges}  manual {len(manual)}  unresolved imports {unresolved}  isolated files {len(isolated)}")
    for f, n in nodes.items():
        for u in n["unresolved"]:
            print(f"  unresolved  {f}: {u}")
    print(f"graph: {docs / '.mentor' / 'graph.json'}")


def cmd_edge(a):
    path = Path(a.docs) / ".mentor" / "edges.json"
    edges = json.loads(read(path) or "[]")
    if any(e["src"] == a.src and e["dst"] == a.dst for e in edges):
        print("edge already stored"); return
    edges.append({"src": a.src, "dst": a.dst, "note": a.note or ""})
    write(path, json.dumps(edges, indent=1, ensure_ascii=False))
    print(f"edge {a.src} -> {a.dst} stored; re-run `net` to merge it")


def load_graph(docs):
    p = Path(docs) / ".mentor" / "graph.json"
    if not p.is_file():
        die(f"{p} missing - run `net` first")
    return json.loads(read(p))["files"]


def stub(src, node, h):
    title = posixpath.basename(src)
    return (f"---\nsource: {src}\nlanguage: {node['lang']}\nstate: STUB\ncrawl: auto\n"
            f"source_hash: {node['hash']}\nsummary: \"\"\n---\n"
            f"# {title}\n\n`{src}`\n\n{MARK_START}\n{MARK_END}\n\n"
            f"## {h['overview']}\n\n## {h['usage']}\n\n## {h['impl']}\n\n## {h['see']}\n")


LINK_RE = re.compile(r"(\[[^\]]*\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")


def relocate(docs, nodes):
    """Move pages and folder indexes when source_root changed; fix relative links in them."""
    layout_file = docs / ".mentor" / "layout.json"
    old_sr = json.loads(read(layout_file) or "{}").get("source_root", "")
    new_sr = source_root(docs)
    moves = {}
    for p, fm in pages(docs):
        if fm["source"] in nodes:
            target = page_of(docs, fm["source"])
            if p.resolve() != target.resolve():
                moves[p.resolve()] = target.resolve()
    if old_sr != new_sr:
        for p in sorted(docs.rglob("README.md")):
            if ".mentor" in p.parts:
                continue
            fm, _ = frontmatter(read(p))
            if not fm or fm.get("mentor") != "index":
                continue
            d = p.parent.relative_to(docs).as_posix()
            d = "" if d == "." else d
            src_dir = d[len("_repo/"):] if d.startswith("_repo/") else (posixpath.join(old_sr, d) if old_sr else d)
            nd = "" if d == "" else rel_for(new_sr, src_dir)  # the root index stays the root index
            target = (docs / nd / "README.md").resolve()
            if target != p.resolve():
                moves[p.resolve()] = target
    if not moves:
        write(layout_file, json.dumps({"source_root": new_sr}))
        return
    superseded = []
    texts = {}
    for old, new in moves.items():
        if new.exists() and new not in moves:
            superseded.append(old)
        texts[old] = read(old)
    for old in superseded:
        moves.pop(old)
        dest = docs / ".mentor" / "superseded" / old.relative_to(docs)
        dest.parent.mkdir(parents=True, exist_ok=True)
        old.rename(dest)
        print(f"  index superseded (target exists), kept in {dest}")
    # rewrite relative links in every mentor page/index, based on where each file and target were
    for p in list(docs.rglob("*.md")):
        if ".mentor" in p.parts:
            continue
        p = p.resolve()
        text = texts.get(p) or read(p)
        fm, _ = frontmatter(text)
        if not fm or not (fm.get("source") or fm.get("mentor") == "index"):
            continue
        new_p = moves.get(p, p)

        def fix(m, p=p, new_p=new_p):
            target = m.group(2)
            if re.match(r"[a-z][\w+.-]*:|#", target):
                return m.group(0)
            path, _, anchor = target.partition("#")
            if not path:
                return m.group(0)
            old_abs = Path(os.path.normpath(p.parent / path))
            new_abs = moves.get(old_abs, old_abs)
            rel = posixpath.relpath(new_abs.as_posix(), new_p.parent.as_posix())
            return m.group(1) + rel + (f"#{anchor}" if anchor else "") + m.group(3)

        out = LINK_RE.sub(fix, text)
        if new_p != p:
            write(new_p, out)
            p.unlink()
        elif out != text:
            write(p, out)
    for d in sorted({o.parent for o in moves}, key=lambda x: -len(x.parts)):
        while d != docs and d.is_dir() and not any(d.iterdir()):
            d.rmdir(); d = d.parent
    write(layout_file, json.dumps({"source_root": new_sr}))
    print(f"relocated {len(moves)} files (source_root {old_sr or '.'!s} -> {new_sr or '.'})")


def cmd_struct(a):
    root, docs, h = Path(a.root).resolve(), Path(a.docs).resolve(), HEADINGS[a.lang]
    nodes = load_graph(docs)
    relocate(docs, nodes)
    created = kept = reset = 0
    for src, node in nodes.items():
        p = page_of(docs, src)
        if p.exists() and not a.force:
            text = read(p)
            fm, _ = frontmatter(text)
            if fm is None:
                print(f"  skip {p}: exists without frontmatter (not a mentor page)"); continue
            if fm.get("source_hash") != node["hash"] and fm.get("state", "STUB") != "STUB":
                write(p, set_fm(text, state="STUB")); reset += 1
            else:
                kept += 1
            continue
        write(p, stub(src, node, h)); created += 1
    orphans = [str(p) for p, fm in pages(docs) if fm["source"] not in nodes]
    print(f"pages created {created}  kept {kept}  changed source -> STUB {reset}  orphans {len(orphans)}")
    for o in orphans:
        print(f"  orphan (source gone): {o}")


def page_rows(docs, root=None):
    rows = []
    for p, fm in pages(docs):
        src = fm["source"]
        stale = None
        if root:
            sp = Path(root) / src
            stale = (not sp.is_file()) or (fm.get("state") != "STUB" and sha(sp) != fm.get("source_hash"))
        rows.append({"page": str(p), "source": src, "state": fm.get("state", "STUB"),
                     "crawl": fm.get("crawl", "auto"), "summary": fm.get("summary", ""), "stale": stale})
    return rows


def find_root(docs):
    try:
        top = subprocess.run(["git", "-C", str(docs), "rev-parse", "--show-toplevel"],
                             capture_output=True, check=True, text=True).stdout.strip()
        return Path(top)
    except (OSError, subprocess.CalledProcessError):
        return None


def cmd_show(a):
    nodes = load_graph(a.docs)
    summaries = {r["source"]: r["summary"] for r in page_rows(a.docs)}
    for src in a.sources:
        n = nodes.get(src)
        if not n:
            print(f"{src}: not in the graph"); continue
        print(f"{src}  [{n['lang']}{', test' if n.get('test') else ''}]  page: {page_of(a.docs, src)}")
        for title, items in (("uses", n["imports"]), ("inferred", [i["dst"] for i in n["inferred"]]), ("used by", n["used_by"])):
            for x in items:
                print(f"  {title:<8} {x}" + (f"  - {summaries[x]}" if summaries.get(x) else ""))
        if n["external"]:
            print(f"  external {', '.join(n['external'])}")


SECTION_NAMES = {k: {HEADINGS[l][k] for l in HEADINGS} for k in ("overview", "usage", "impl")}


def sections(body):
    """{heading: text} of the `## ` sections of a page body, HTML comments removed."""
    out, cur = {}, None
    for line in re.sub(r"<!--.*?-->", "", body, flags=re.S).splitlines():
        if line.startswith("## "):
            cur = line[3:].strip(); out[cur] = []
        elif cur:
            out[cur].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def section(secs, key):
    return next((v for k, v in secs.items() if k in SECTION_NAMES[key]), "")


def lint_page(docs, p, fm, body):
    """Problems of a page against what its state promises (the output of each finished phase)."""
    state = fm.get("state", "STUB")
    level = STATES.index(state) if state in STATES else 0
    secs, probs = sections(body), []
    crawl = fm.get("crawl", "auto")
    if level >= 1:
        if not fm.get("summary"):
            probs.append("summary empty")
        elif len(fm["summary"]) > 140:
            probs.append("summary longer than 140 chars")
        if crawl not in ("deep", "light", "skip"):
            probs.append(f"crawl is '{crawl}', not deep/light/skip")
        if not section(secs, "overview"):
            probs.append("overview empty")
    if level >= 2 and crawl in ("deep", "light"):
        note = Path(docs) / ".mentor" / "crawl" / (fm["source"] + ".md")
        if not read(note).strip():
            probs.append("crawl notes missing")
        elif crawl == "deep" and not re.search(r"\b[Ll]\d+|:\d+", read(note)):
            probs.append("deep crawl notes quote no line numbers")
    if level >= 3:
        if crawl != "skip":
            for key, name in (("usage", "usage"), ("impl", "implementation")):
                if not section(secs, key):
                    probs.append(f"{name} empty")
        text = re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S)
        for target in re.findall(r"\[[^\]]*\]\(([^)\s#]+)[^)]*\)", text):
            if not re.match(r"[a-z][\w+.-]*:", target) and not (p.parent / target).exists():
                probs.append(f"broken link {target}")
    return probs


def cmd_lint(a):
    docs = Path(a.docs).resolve()
    wanted = set(a.sources or [])
    if a.batch:
        wanted |= {x.strip() for x in read(a.batch).splitlines() if x.strip()}
    bad = checked = 0
    for p, fm in pages(docs):
        src = fm["source"]
        if wanted and src not in wanted:
            continue
        if a.under and not src.startswith(a.under.rstrip("/") + "/"):
            continue
        if a.state and fm.get("state") != a.state:
            continue
        checked += 1
        _, body = frontmatter(read(p))
        probs = lint_page(docs, p, fm, body)
        if probs:
            bad += 1
            print(f"{src}: {'; '.join(probs)}")
    print(f"lint: {checked} pages checked, {bad} with problems")
    sys.exit(1 if bad else 0)


def cmd_ignore(a):
    """Print .git/info/exclude lines covering only what mentor writes into DIR (relative to the repo)."""
    docs = Path(a.docs).resolve()
    root = Path(a.root).resolve() if a.root else find_root(docs)
    base = docs.relative_to(root).as_posix() if root else docs.as_posix()
    tracked = set()
    if root:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "--", base], capture_output=True, text=True).stdout
        tracked = set(out.split())
    tops = set()
    for p in docs.rglob("*.md"):
        rel = p.relative_to(docs)
        if rel.parts[0] == ".mentor":
            continue
        fm, _ = frontmatter(read(p))
        if fm and (fm.get("source") or fm.get("mentor") == "index"):
            tops.add(rel.parts[0] + ("/" if len(rel.parts) > 1 else ""))
    lines = [f"/{base}/.mentor/"]
    for t in sorted(tops):
        full = f"{base}/{t}"
        if any(x == full.rstrip("/") or x.startswith(full) for x in tracked):
            print(f"# NOT ignored, holds tracked files: /{full}", file=sys.stderr); continue
        lines.append(f"/{full}")
    print("\n".join(lines))


def cmd_status(a):
    root = Path(a.root) if a.root else find_root(Path(a.docs).resolve())
    rows = page_rows(a.docs, root)
    if a.under:
        rows = [r for r in rows if r["source"].startswith(a.under.rstrip("/") + "/") or r["source"] == a.under]
    if a.state:
        rows = [r for r in rows if r["state"] == a.state]
    if a.json:
        print(json.dumps(rows, indent=1, ensure_ascii=False)); return
    counts = {s: 0 for s in STATES}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    print("  ".join(f"{s} {n}" for s, n in counts.items()) + f"  | total {len(rows)}"
          + (f"  stale {sum(1 for r in rows if r['stale'])}" if root else ""))
    if a.state or a.under:
        for r in rows:
            print(f"  {r['state']:<9} {r['source']}{'  (stale)' if r['stale'] else ''}")


def cmd_set(a):
    if a.state not in STATES:
        die(f"state must be one of {' '.join(STATES)}")
    docs = Path(a.docs).resolve()
    root = Path(a.root).resolve() if a.root else find_root(docs)
    for item in a.items:
        p = Path(item) if item.endswith(".md") and Path(item).is_file() else page_of(docs, item)
        if not p.is_file():
            print(f"  missing page: {item}"); continue
        text = read(p)
        fm, _ = frontmatter(text)
        if not fm or not fm.get("source"):
            print(f"  not a mentor page: {p}"); continue
        vals = {"state": a.state}
        if root and (root / fm.get("source", "")).is_file():
            vals["source_hash"] = sha(root / fm["source"])
        write(p, set_fm(text, **vals))
        print(f"  {a.state:<9} {fm.get('source', p)}")


def links_block(docs, page, node, summaries, h):
    def item(src):
        s = summaries.get(src, "")
        return f"- [{src}]({rel_link(page, page_of(docs, src))})" + (f" - {s}" if s else "")

    lines = [MARK_START]
    sections = [(h["uses"], [item(s) for s in node["imports"]] +
                 [item(i["dst"]) + (f" _(inferred: {i['note']})_" if i["note"] else " _(inferred)_") for i in node["inferred"]]),
                (h["used_by"], [item(s) for s in node["used_by"]])]
    for title, items in sections:
        if items:
            lines += [f"**{title}:**", ""] + items + [""]
    if node["external"]:
        lines += [f"**{h['external']}:** " + ", ".join(f"`{x}`" for x in node["external"]), ""]
    if node["assets"]:
        lines += [f"**{h['assets']}:** " + ", ".join(f"`{x}`" for x in node["assets"]), ""]
    lines.append(MARK_END)
    return "\n".join(lines)


def replace_block(text, block):
    i, j = text.find(MARK_START), text.find(MARK_END)
    if i < 0 or j < i:
        return None
    return text[:i] + block + text[j + len(MARK_END):]


def cmd_link(a):
    root, docs, h = Path(a.root).resolve(), Path(a.docs).resolve(), HEADINGS[a.lang]
    nodes = load_graph(docs)
    rows = page_rows(docs)
    summaries = {r["source"]: r["summary"] for r in rows}
    linked = missing_markers = 0
    for r in rows:
        node = nodes.get(r["source"])
        if not node:
            continue
        p = Path(r["page"])
        text = read(p)
        new = replace_block(text, links_block(docs, p, node, summaries, h))
        if new is None:
            missing_markers += 1
            print(f"  no {MARK_START} block, left as is: {p}"); continue
        if r["state"] == "WRITTEN":
            new = set_fm(new, state="LINKED")
            linked += 1
        if new != text:
            write(p, new)

    # folder indexes
    sr = source_root(docs)
    dirs = {}
    for src in nodes:
        d = posixpath.dirname(rel_for(sr, src))
        dirs.setdefault(d, {"files": [], "dirs": set()})["files"].append(src)
        while d:
            parent = posixpath.dirname(d)
            dirs.setdefault(parent, {"files": [], "dirs": set()})["dirs"].add(d)
            d = parent
    skipped = []
    for d, content in sorted(dirs.items()):
        readme = docs / d / "README.md" if d else docs / "README.md"
        lines = [MARK_START]
        if not d:
            entry = sorted(f for f, n in nodes.items() if not n["used_by"] and n["imports"] and not n.get("test") and not n.get("barrel"))
            hubs = sorted(nodes, key=lambda f: -len(nodes[f]["used_by"]))[:10]
            lines += [f"## {h['nav']}", "", h["nav_text"].format(uses=h["uses"], used_by=h["used_by"]), ""]
            if entry:
                lines += [f"## {h['entry']}", ""] + [f"- [{f}]({rel_link(readme, page_of(docs, f))})"
                                                      + (f" - {summaries[f]}" if summaries.get(f) else "") for f in entry[:30]] + [""]
            lines += [f"## {h['hubs']}", ""] + [f"- [{f}]({rel_link(readme, page_of(docs, f))}) ({len(nodes[f]['used_by'])})"
                                                for f in hubs if nodes[f]["used_by"]] + [""]
        if content["dirs"]:
            lines += [f"## {h['folders'] if d else h['modules']}", ""] + [
                f"- [{posixpath.basename(x)}/]({rel_link(readme, docs / x / 'README.md')})" for x in sorted(content["dirs"])] + [""]
        if content["files"]:
            lines += [f"## {h['files']}", ""] + [
                f"- [{posixpath.basename(f)}]({rel_link(readme, page_of(docs, f))})" + (f" - {summaries[f]}" if summaries.get(f) else "")
                for f in sorted(content["files"])] + [""]
        lines.append(MARK_END)
        block = "\n".join(lines)
        if readme.exists():
            text = read(readme)
            new = replace_block(text, block)
            if new is None:
                skipped.append(str(readme)); continue
        else:
            full = d[len("_repo/"):] if d.startswith("_repo/") else (posixpath.join(sr, d) if sr and d else (sr or d))
            title = (full + "/") if full else Path(root).name
            new = f"---\nmentor: index\n---\n# {title}\n\n{block}\n"
        if not readme.exists() or new != read(readme):
            write(readme, new)
    print(f"pages linked {linked}  folder indexes {len(dirs) - len(skipped)}  pages without block {missing_markers}")
    for s in skipped:
        print(f"  README without {MARK_START} block, not touched: {s}")
    sys.exit(check(docs))


def check(docs):
    broken = 0
    for p in sorted(Path(docs).rglob("*.md")):
        if ".mentor" in p.parts:
            continue
        text = re.sub(r"```.*?```|`[^`\n]*`", "", read(p), flags=re.S)
        for target in re.findall(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", text):
            if re.match(r"[a-z][\w+.-]*:|#", target):
                continue
            t = target.split("#")[0]
            if t and not (p.parent / t).exists():
                broken += 1
                print(f"  broken link {p}: {target}")
    print(f"broken links {broken}")
    return 1 if broken else 0


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("net"); s.add_argument("root"); s.add_argument("--docs", required=True)
    s.add_argument("--include", action="append"); s.add_argument("--exclude", action="append")
    s.add_argument("--no-tests", action="store_true")
    s.add_argument("--source-root", help="repo folder that page paths are relative to (e.g. app/); files outside go under _repo/")
    s = sub.add_parser("edge"); s.add_argument("docs"); s.add_argument("src"); s.add_argument("dst"); s.add_argument("--note")
    s = sub.add_parser("struct"); s.add_argument("root"); s.add_argument("--docs", required=True)
    s.add_argument("--lang", default="en", choices=sorted(HEADINGS)); s.add_argument("--force", action="store_true")
    s = sub.add_parser("status"); s.add_argument("docs"); s.add_argument("--state"); s.add_argument("--under")
    s.add_argument("--root"); s.add_argument("--json", action="store_true")
    s = sub.add_parser("lint"); s.add_argument("docs"); s.add_argument("sources", nargs="*")
    s.add_argument("--batch", help="file with one source path per line"); s.add_argument("--under"); s.add_argument("--state")
    s = sub.add_parser("ignore"); s.add_argument("docs"); s.add_argument("--root")
    s = sub.add_parser("show"); s.add_argument("docs"); s.add_argument("sources", nargs="+")
    s = sub.add_parser("set"); s.add_argument("docs"); s.add_argument("state"); s.add_argument("items", nargs="+"); s.add_argument("--root")
    s = sub.add_parser("link"); s.add_argument("root"); s.add_argument("--docs", required=True)
    s.add_argument("--lang", default="en", choices=sorted(HEADINGS))
    s = sub.add_parser("check"); s.add_argument("docs")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        sys.exit(check(a.docs))
    {"net": cmd_net, "edge": cmd_edge, "struct": cmd_struct, "status": cmd_status, "show": cmd_show, "ignore": cmd_ignore, "lint": cmd_lint,
     "set": cmd_set, "link": cmd_link}[a.cmd](a)


if __name__ == "__main__":
    main(sys.argv[1:])
