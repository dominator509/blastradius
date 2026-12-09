"""Static scan of a Python repo into plain records (no database here).

Produces modules, symbols, import edges, call edges and, when the repo is a
git checkout, commits with the modules they touched. Only the standard
library is used. Author names and emails are never read.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from dataclasses import dataclass, field

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".tox", "build", "dist", ".mypy_cache", ".rl"}
MAX_FILES_PER_COMMIT = 30  # bulk reformat commits say nothing about coupling


@dataclass
class Scan:
    modules: list = field(default_factory=list)   # {name, path, loc, doc}
    symbols: list = field(default_factory=list)   # {id, name, kind, module, line, doc}
    imports: list = field(default_factory=list)   # {src, dst, line}
    calls: list = field(default_factory=list)     # {src, dst}
    commits: list = field(default_factory=list)   # {sha, ts, files:[module,...]}


def module_name(rel_path: str) -> str:
    parts = rel_path[:-3].split(os.sep)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or "__init__"


def iter_py_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                full = os.path.join(dirpath, fn)
                yield os.path.relpath(full, root)


_RANK = {"eager": 0, "lazy": 1, "typing": 2}


def _add_import(out, seen, src, dst, line, kind):
    """One edge per (src, dst); the strongest kind wins (eager > lazy > typing)."""
    key = (src, dst)
    if key in seen:
        e = seen[key]
        if _RANK[kind] < _RANK[e["kind"]]:
            e["kind"], e["line"] = kind, line
        return
    e = {"src": src, "dst": dst, "line": line, "kind": kind}
    seen[key] = e
    out.imports.append(e)


def _first_line(doc):
    if not doc:
        return ""
    return doc.strip().splitlines()[0][:200]


def _resolve_module(name: str, known: set):
    """Longest known module that is a prefix of the dotted name."""
    parts = name.split(".")
    while parts:
        cand = ".".join(parts)
        if cand in known:
            return cand
        parts.pop()
    return None


def _abs_from(node: ast.ImportFrom, current: str, is_pkg: bool):
    if node.level == 0:
        return node.module or ""
    base = current.split(".")
    if not is_pkg:
        base = base[:-1]
    base = base[: max(0, len(base) - (node.level - 1))] if node.level > 1 else base
    return ".".join([p for p in base + (node.module.split(".") if node.module else []) if p])


def _import_kinds(tree) -> dict:
    """id(import node) -> 'eager' | 'lazy' (inside a function) | 'typing' (inside if TYPE_CHECKING)."""
    kinds = {}

    tc_names = {"TYPE_CHECKING"}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module in ("typing", "typing_extensions"):
            for a in n.names:
                if a.name == "TYPE_CHECKING" and a.asname:
                    tc_names.add(a.asname)

    def walk(node, kind):
        for child in ast.iter_child_nodes(node):
            k = kind
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and kind == "eager":
                k = "lazy"
            if isinstance(child, ast.If):
                t = child.test
                name = t.id if isinstance(t, ast.Name) else (t.attr if isinstance(t, ast.Attribute) else "")
                if name in tc_names:
                    for c in child.body:
                        walk_one(c, "typing")
                    for c in child.orelse:
                        walk_one(c, k)
                    continue
            walk_one(child, k)

    def walk_one(node, kind):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            kinds[id(node)] = kind
        walk(node, "lazy" if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and kind == "eager") else kind)

    walk(tree, "eager")
    return kinds


def scan_repo(root: str, git: bool = True) -> Scan:
    root = os.path.abspath(root)
    files = list(iter_py_files(root))
    names = {module_name(f): f for f in files}
    known = set(names)
    out = Scan()
    trees = {}
    for mod, rel in names.items():
        with open(os.path.join(root, rel), "r", encoding="utf-8", errors="replace") as fh:
            src = fh.read()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            tree = ast.parse("")
        trees[mod] = tree
        out.modules.append({"name": mod, "path": rel.replace(os.sep, "/"), "loc": src.count("\n") + 1,
                            "doc": _first_line(ast.get_docstring(tree))})

    sym_ids = {}  # (module, name) -> id
    for mod, tree in trees.items():
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                sid = f"{mod}:{node.name}"
                if (mod, node.name) in sym_ids:  # overloads and redefinitions: keep the first
                    continue
                sym_ids[(mod, node.name)] = sid
                out.symbols.append({"id": sid, "name": node.name, "module": mod, "line": node.lineno,
                                    "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                                    "doc": _first_line(ast.get_docstring(node))})

    seen_imp = {}
    seen_call = set()
    for mod, tree in trees.items():
        is_pkg = names[mod].endswith("__init__.py")
        kinds = _import_kinds(tree)
        mod_alias = {}      # local alias -> module
        name_alias = {}     # local name -> (module, symbol)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    tgt = _resolve_module(a.name, known)
                    if tgt and tgt != mod:
                        if a.asname:
                            mod_alias[a.asname] = tgt
                        elif "." not in a.name:
                            mod_alias[a.name] = tgt
                        _add_import(out, seen_imp, mod, tgt, node.lineno, kinds.get(id(node), "eager"))
            elif isinstance(node, ast.ImportFrom):
                base = _abs_from(node, mod, is_pkg)
                tgt = _resolve_module(base, known) if base else None
                for a in node.names:
                    sub = _resolve_module(f"{base}.{a.name}", known) if base else None
                    dst = sub if sub and sub != tgt else tgt
                    if dst and dst != mod:
                        _add_import(out, seen_imp, mod, dst, node.lineno, kinds.get(id(node), "eager"))
                    if sub and sub != tgt:
                        mod_alias[a.asname or a.name] = sub
                    elif tgt:
                        name_alias[a.asname or a.name] = (tgt, a.name)
        for top in tree.body:
            if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            src_id = sym_ids[(mod, top.name)]
            for node in ast.walk(top):
                if not isinstance(node, ast.Call):
                    continue
                dst = None
                f = node.func
                if isinstance(f, ast.Name):
                    if (mod, f.id) in sym_ids:
                        dst = sym_ids[(mod, f.id)]
                    elif f.id in name_alias and name_alias[f.id] in sym_ids:
                        dst = sym_ids[name_alias[f.id]]
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in mod_alias:
                    dst = sym_ids.get((mod_alias[f.value.id], f.attr))
                if dst and dst != src_id and (src_id, dst) not in seen_call:
                    seen_call.add((src_id, dst))
                    out.calls.append({"src": src_id, "dst": dst})

    if git:
        out.commits = _git_commits(root, {v.replace(os.sep, "/"): k for k, v in names.items()})
    return out


def _git_commits(root: str, path_to_mod: dict):
    try:
        raw = subprocess.run(
            ["git", "-C", root, "log", "--relative", "--name-only", "--no-merges", "--pretty=format:@@%H|%ct"],
            capture_output=True, text=True, check=True, timeout=60).stdout
    except (subprocess.SubprocessError, OSError):
        print("warning: git history unavailable, co-change data will be empty", file=sys.stderr)
        return []
    commits, cur = [], None
    for line in raw.splitlines():
        if line.startswith("@@"):
            sha, ts = line[2:].split("|")
            cur = {"sha": sha[:12], "ts": int(ts), "files": []}
            commits.append(cur)
        elif line.strip() and cur is not None and line.strip() in path_to_mod:
            m = path_to_mod[line.strip()]
            if m not in cur["files"]:
                cur["files"].append(m)
    return [c for c in commits if 1 <= len(c["files"]) <= MAX_FILES_PER_COMMIT]
