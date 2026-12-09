"""Command line: blastradius index|impact|check|cycles|hubs|dead|path|search|find|stats|mcp-config."""
from __future__ import annotations

import argparse
import json
import subprocess
import os
import sys

from . import graph
from .scan import scan_repo


def _out(data, as_json):
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    if isinstance(data, list):
        for row in data:
            print("  ".join(f"{k}={v}" for k, v in row.items()) if isinstance(row, dict) else row)
    elif isinstance(data, dict):
        for k, v in data.items():
            print(f"{k}: {v}")
    else:
        print(data)


def _by_distance(rows_or_map):
    items = rows_or_map.items() if isinstance(rows_or_map, dict) else [(r["module"], r["distance"]) for r in rows_or_map]
    groups = {}
    for m, d in items:
        groups.setdefault(d, []).append(m)
    return groups


def _print_radius(title, groups):
    total = sum(len(v) for v in groups.values())
    print(f"{title}: {total} module(s) affected")
    for d in sorted(groups):
        label = "imports it directly" if d == 1 else f"{d} imports away"
        print(f"  distance {d} ({label}): {', '.join(sorted(groups[d]))}")


def _render_impact(r):
    _print_radius(f"{r['module']}", _by_distance(r["dependents"]))
    if r["cross_module_callers"]:
        print("  calls into it from other modules:")
        seen = {}
        for c in r["cross_module_callers"]:
            seen.setdefault(c["callee"], set()).add(c["caller"])
        for callee, callers in sorted(seen.items()):
            print(f"    {callee} <- {', '.join(sorted(callers))}")
    if r["co_change_partners"]:
        print("  changes together with (git): " + ", ".join(f"{p['module']} ({p['commits']})" for p in r["co_change_partners"][:5]))
    if r["hidden_coupling"]:
        print("  HIDDEN coupling (no import path either way): " + ", ".join(f"{p['module']} ({p['commits']} commits)" for p in r["hidden_coupling"]))


def _render_check(r):
    if r["changed"]:
        _print_radius("changed " + ", ".join(r["changed"]), _by_distance(r["affected"]))
    if r["unknown"]:
        print("  not in the index: " + ", ".join(r["unknown"]))
    print(("OK" if r["ok"] else "FAIL") + (": " + r["reason"] if r["reason"] else ""))


def _git_diff_files(ref):
    out = subprocess.run(["git", "diff", "--name-only", ref], capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"git diff failed: {out.stderr.strip()}")
    return [f for f in out.stdout.splitlines() if f.endswith(".py")]


def build_parser():
    p = argparse.ArgumentParser(prog="blastradius", description="Code impact graph on Relate.")
    p.add_argument("--db", default="graph.rl", help="Relate store path (default graph.rl)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("index", help="scan a repo and (re)build the graph")
    s.add_argument("repo")
    s.add_argument("--no-git", action="store_true")
    s = sub.add_parser("impact", help="what breaks if this module changes")
    s.add_argument("module")
    s = sub.add_parser("check", help="blast radius of changed files; exit 1 over --max, exit 2 if nothing matched")
    s.add_argument("files", nargs="*")
    s.add_argument("--git-diff", metavar="REF", help="use the .py files changed since REF (e.g. origin/main) instead of listing files")
    s.add_argument("--max", type=int, default=None)
    s = sub.add_parser("cycles", help="modules in import cycles (eager imports only unless --all)")
    s.add_argument("--all", action="store_true", help="also count lazy and TYPE_CHECKING imports")
    s = sub.add_parser("hubs", help="most depended-on modules")
    s.add_argument("--limit", type=int, default=10)
    s = sub.add_parser("dead", help="functions and classes nothing calls")
    s.add_argument("--limit", type=int, default=50)
    s = sub.add_parser("path", help="shortest import chain between modules")
    s.add_argument("src")
    s.add_argument("dst")
    s = sub.add_parser("search", help="full-text search over symbol and module names and docs")
    s.add_argument("text")
    s = sub.add_parser("find", help="hybrid (vector + full-text) symbol search with importer counts")
    s.add_argument("text")
    s.add_argument("--limit", type=int, default=8)
    sub.add_parser("stats", help="node and edge counts")
    sub.add_parser("mcp-config", help="print the read-only MCP server config for this store")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd == "mcp-config":
        cfg = {"mcpServers": {"blastradius": {"command": "relate",
               "args": ["serve", "--mcp", "stdio", "--database", a.db, "--read-only"]}}}
        print(json.dumps(cfg, indent=2))
        return 0
    if a.cmd == "index":
        if not os.path.isdir(a.repo):
            print(f"not a directory: {a.repo}", file=sys.stderr)
            return 2
        scan = scan_repo(a.repo, git=not a.no_git)
        _out(graph.rebuild(a.db, scan), a.json)
        return 0
    try:
        conn = graph.open_store(a.db, must_exist=True)
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        return 2
    try:
        if a.cmd == "stats":
            _out(graph.counts(conn), a.json)
        elif a.cmd == "impact":
            m = graph.resolve(conn, a.module)
            if not m:
                print(f"no such module: {a.module}", file=sys.stderr)
                return 2
            r = graph.impact(conn, m)
            _out(r, True) if a.json else _render_impact(r)
        elif a.cmd == "check":
            diff_files = _git_diff_files(a.git_diff) if a.git_diff else []
            files = list(a.files) + diff_files
            if not files and a.git_diff:
                print("OK: no Python files changed")
                return 0
            if not files:
                print("nothing to check: pass files or --git-diff REF", file=sys.stderr)
                return 2
            r = graph.check(conn, files, a.max)
            _out(r, True) if a.json else _render_check(r)
            return 0 if r["ok"] else (2 if not r["changed"] else 1)
        elif a.cmd == "cycles":
            _out(graph.cycles(conn, a.all), a.json)
        elif a.cmd == "hubs":
            _out(graph.hubs(conn, a.limit), a.json)
        elif a.cmd == "dead":
            _out(graph.dead_symbols(conn, a.limit), a.json)
        elif a.cmd == "path":
            src, dst = graph.resolve(conn, a.src), graph.resolve(conn, a.dst)
            r = graph.path(conn, src, dst) if src and dst else None
            _out({"chain": r}, a.json)
            return 0 if r else 1
        elif a.cmd == "find":
            _out(graph.hybrid_search(conn, a.text, a.limit), a.json)
        elif a.cmd == "search":
            _out(graph.search(conn, a.text), a.json)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
