"""Load a Scan into a Relate store and answer questions with Cypher."""
from __future__ import annotations

import os

import relate

from .embed import DIM, embed
from .scan import Scan

SCHEMA = [
    "CREATE FULLTEXT INDEX symbol_text IF NOT EXISTS FOR (s:Symbol) ON EACH [s.name, s.doc]",
    "CREATE FULLTEXT INDEX module_text IF NOT EXISTS FOR (m:Module) ON EACH [m.name, m.doc]",
    "CREATE VECTOR INDEX symbol_vec IF NOT EXISTS FOR (s:Symbol) ON (s.embedding) "
    "OPTIONS {indexConfig: {`vector.dimensions`: " + str(DIM) + ", `vector.similarity_function`: 'cosine'}}",
]


def open_store(path: str, must_exist: bool = False):
    """Open a store. With must_exist, a missing file is an error instead of a new empty store."""
    if must_exist and path != ":memory:" and not os.path.exists(path):
        raise FileNotFoundError(f"no such store: {path} (run `blastradius index` first)")
    return relate.connect(path)


def rebuild(path: str, scan: Scan) -> dict:
    """Atomic rebuild: write a sibling temp store, swap it in only after the load commits.

    A failed scan or load leaves the previous store untouched.
    """
    if path == ":memory:":
        conn = relate.connect(path)
        return load(conn, scan)
    if not path.endswith(".rl"):
        raise ValueError("store path must end in .rl (a single-file Relate store) or be :memory:")
    tmp = path[:-3] + ".tmp.rl"
    for stale in (tmp, tmp + "-wal"):
        if os.path.exists(stale):
            os.remove(stale)
    conn = relate.connect(tmp)
    try:
        result = load(conn, scan)
    except Exception:
        conn.close()
        for stale in (tmp, tmp + "-wal"):
            if os.path.exists(stale):
                os.remove(stale)
        raise
    conn.close()
    os.replace(tmp, path)
    return result


def load(conn, scan: Scan) -> dict:
    """Write the scan in one transaction. Returns counts."""
    conn.autocommit = False
    try:
        for stmt in SCHEMA:
            conn.execute(stmt)
        conn.execute(
            "UNWIND $rows AS r CREATE (:Module {name: r.name, path: r.path, loc: r.loc, doc: r.doc})",
            {"rows": scan.modules})
        conn.execute(
            "UNWIND $rows AS r MATCH (m:Module {name: r.module}) "
            "CREATE (m)-[:DEFINES]->(:Symbol {id: r.id, name: r.name, kind: r.kind, module: r.module, line: r.line, doc: r.doc, "
            "embedding: vector(r.emb, " + str(DIM) + ", FLOAT32)})",
            {"rows": [dict(x, emb=embed(f"{x['name']} {x['doc']}")) for x in scan.symbols]})
        conn.execute(
            "UNWIND $rows AS r MATCH (a:Module {name: r.src}), (b:Module {name: r.dst}) "
            "CREATE (a)-[:IMPORTS {line: r.line, kind: r.kind}]->(b)", {"rows": scan.imports})
        conn.execute(
            "UNWIND $rows AS r MATCH (a:Symbol {id: r.src}), (b:Symbol {id: r.dst}) "
            "CREATE (a)-[:CALLS]->(b)", {"rows": scan.calls})
        commits = [{"sha": c["sha"], "ts": c["ts"], "files": c["files"]} for c in scan.commits]
        if commits:
            conn.execute("UNWIND $rows AS r CREATE (:Commit {sha: r.sha, ts: r.ts})", {"rows": commits})
            conn.execute(
                "UNWIND $rows AS r UNWIND r.files AS f "
                "MATCH (c:Commit {sha: r.sha}), (m:Module {name: f}) CREATE (c)-[:TOUCHED]->(m)",
                {"rows": commits})
            # derive co-change edges from the graph itself
            conn.execute(
                "MATCH (a:Module)<-[:TOUCHED]-(c:Commit)-[:TOUCHED]->(b:Module) WHERE a.name < b.name "
                "WITH a, b, count(c) AS n WHERE n >= 2 "
                "CREATE (a)-[:CO_CHANGES {n: n}]->(b)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.autocommit = True
    return counts(conn)


def counts(conn) -> dict:
    out = {}
    for label in ("Module", "Symbol", "Commit"):
        out[label.lower() + "s"] = conn.execute(f"MATCH (n:{label}) RETURN count(n) AS n").single()["n"]
    for rel in ("IMPORTS", "CALLS", "TOUCHED", "CO_CHANGES"):
        out[rel.lower()] = conn.execute(f"MATCH ()-[r:{rel}]->() RETURN count(r) AS n").single()["n"]
    return out


def _rows(conn, q, p=None):
    return [dict(r) for r in conn.execute(q, p or {})]


def resolve(conn, name: str):
    """Exact module name or path, a path with extra leading directories, else a unique dotted suffix."""
    name = name.replace("\\", "/")
    r = _rows(conn, "MATCH (m:Module) WHERE m.name = $n OR m.path = $n RETURN m.name AS name", {"n": name})
    if r:
        return r[0]["name"]
    # a path from a git diff may carry a prefix the index root did not (src/pkg/x.py vs pkg/x.py)
    r = _rows(conn, "MATCH (m:Module) WHERE $n ENDS WITH ('/' + m.path) RETURN m.name AS name, size(m.path) AS n "
                    "ORDER BY n DESC, name", {"n": name})
    if r:
        return r[0]["name"]
    r = _rows(conn, "MATCH (m:Module) WHERE m.name ENDS WITH $s RETURN m.name AS name ORDER BY name", {"s": "." + name})
    if len(r) == 1:
        return r[0]["name"]
    return None


def impact(conn, module: str, max_depth: int = 8):
    """Everything that breaks if `module` changes: transitive importers, with distance."""
    deps = _rows(conn,
        "MATCH p = shortestPath((x:Module)-[:IMPORTS*1.." + str(int(max_depth)) + "]->(t:Module {name: $n})) "
        "WHERE x.name <> $n RETURN x.name AS module, length(p) AS distance ORDER BY distance, module", {"n": module})
    partners = _rows(conn,
        "MATCH (t:Module {name: $n})-[r:CO_CHANGES]-(o:Module) RETURN o.name AS module, r.n AS commits "
        "ORDER BY commits DESC, module LIMIT 10", {"n": module})
    # hidden: changes together, yet neither imports the other, directly or through a chain
    quiet = _rows(conn,
        "MATCH (t:Module {name: $n})-[r:CO_CHANGES]-(o:Module) "
        "WHERE NOT EXISTS { MATCH (o)-[:IMPORTS*1..8]->(t) } AND NOT EXISTS { MATCH (t)-[:IMPORTS*1..8]->(o) } "
        "RETURN o.name AS module, r.n AS commits ORDER BY commits DESC, module LIMIT 10", {"n": module})
    callers = _rows(conn,
        "MATCH (a:Symbol)-[:CALLS]->(b:Symbol {module: $n}) WHERE a.module <> $n "
        "RETURN a.id AS caller, b.id AS callee ORDER BY caller, callee LIMIT 50", {"n": module})
    return {"module": module, "dependents": deps, "co_change_partners": partners,
            "hidden_coupling": quiet, "cross_module_callers": callers,
            "score": len(deps) + sum(1 for _ in quiet)}


def check(conn, changed: list, max_radius: int | None = None):
    """Blast radius of a set of changed files (paths or module names), in one Cypher query."""
    mods, unknown = [], []
    for c in changed:
        m = resolve(conn, c)
        if m and m not in mods:
            mods.append(m)
        elif not m:
            unknown.append(c)
    rows = _rows(conn,
        "UNWIND $mods AS n MATCH (t:Module {name: n}) "
        "MATCH p = shortestPath((x:Module)-[:IMPORTS*1..8]->(t)) WHERE NOT x.name IN $mods "
        "RETURN x.name AS module, min(length(p)) AS distance ORDER BY distance, module", {"mods": mods}) if mods else []
    res = {"changed": mods, "unknown": unknown, "affected": {r["module"]: r["distance"] for r in rows},
           "radius": len(rows)}
    res["ok"] = bool(mods) and (max_radius is None or res["radius"] <= max_radius)
    res["reason"] = "no changed file is in the index" if not mods else (
        "" if res["ok"] else f"radius {res['radius']} is over the limit {max_radius}")
    return res


def cycles(conn, include_lazy: bool = False):
    """Modules on an import cycle (up to 8 hops: deeper searches exhaust memory on real repos). By default only eager (top-level) imports count:
    lazy and TYPE_CHECKING imports are the usual, deliberate way to break a cycle."""
    where = "" if include_lazy else "WHERE ALL(r IN rels WHERE r.kind = 'eager') "
    return _rows(conn,
        "MATCH p = (a:Module)-[:IMPORTS*1..8]->(a) WITH a, relationships(p) AS rels " + where +
        "RETURN DISTINCT a.name AS module ORDER BY module")


def hubs(conn, limit: int = 10):
    return _rows(conn,
        "MATCH (m:Module) OPTIONAL MATCH (m)<-[i:IMPORTS]-(:Module) WITH m, count(i) AS fan_in "
        "OPTIONAL MATCH (m)-[o:IMPORTS]->(:Module) WITH m, fan_in, count(o) AS fan_out "
        "RETURN m.name AS module, fan_in, fan_out, m.loc AS loc ORDER BY fan_in DESC, fan_out DESC, module LIMIT $k",
        {"k": limit})


def dead_symbols(conn, limit: int = 50):
    return _rows(conn,
        "MATCH (s:Symbol) WHERE NOT EXISTS { MATCH (:Symbol)-[:CALLS]->(s) } AND NOT s.name STARTS WITH '_' "
        "AND NOT s.name = 'main' RETURN s.id AS symbol, s.kind AS kind, s.line AS line ORDER BY symbol LIMIT $k",
        {"k": limit})


def path(conn, a: str, b: str):
    r = _rows(conn,
        "MATCH p = shortestPath((x:Module {name: $a})-[:IMPORTS*1..12]->(y:Module {name: $b})) "
        "RETURN [n IN nodes(p) | n.name] AS chain", {"a": a, "b": b})
    return r[0]["chain"] if r else None


def search(conn, text: str, limit: int = 10):
    text = _ft_query(text)
    if not text:
        return {"symbols": [], "modules": []}
    syms = _rows(conn,
        "MATCH (s:Symbol) SEARCH s IN (FULLTEXT INDEX symbol_text FOR $q LIMIT $k) SCORE AS score "
        "RETURN s.id AS symbol, s.kind AS kind, s.doc AS doc, score ORDER BY score DESC, symbol",
        {"q": text, "k": limit})
    mods = _rows(conn,
        "MATCH (m:Module) SEARCH m IN (FULLTEXT INDEX module_text FOR $q LIMIT $k) SCORE AS score "
        "RETURN m.name AS module, m.doc AS doc, score ORDER BY score DESC, module",
        {"q": text, "k": limit})
    return {"symbols": syms, "modules": mods}


def hybrid_search(conn, text: str, limit: int = 8, k: int = 20):
    """Vector + full-text search fused by reciprocal rank, then one graph hop per hit.

    Each hit carries how many modules import the symbol's module, so a result
    answers "where is it" and "how risky is it to touch" together.
    """
    vec = _rows(conn,
        "MATCH (s:Symbol) SEARCH s IN (VECTOR INDEX symbol_vec FOR $v LIMIT $k) SCORE AS score "
        "RETURN s.id AS id ORDER BY score DESC, id", {"v": embed(text), "k": k})
    ft = _rows(conn,
        "MATCH (s:Symbol) SEARCH s IN (FULLTEXT INDEX symbol_text FOR $q LIMIT $k) SCORE AS score "
        "RETURN s.id AS id ORDER BY score DESC, id", {"q": _ft_query(text), "k": k}) if _ft_query(text) else []
    fused = {}
    for ranked, name in ((vec, "vector"), (ft, "fulltext")):
        for i, r in enumerate(ranked):
            e = fused.setdefault(r["id"], {"id": r["id"], "rrf": 0.0, "from": []})
            e["rrf"] += 1.0 / (60 + i + 1)
            e["from"].append(name)
    top = sorted(fused.values(), key=lambda e: (-e["rrf"], e["id"]))[:limit]
    if not top:
        return []
    info = {r["id"]: r for r in _rows(conn,
        "UNWIND $ids AS i MATCH (s:Symbol {id: i}) "
        "OPTIONAL MATCH (s)<-[:DEFINES]-(m:Module) "
        "OPTIONAL MATCH (m)<-[:IMPORTS]-(d:Module) "
        "RETURN i AS id, s.kind AS kind, s.doc AS doc, m.name AS module, count(DISTINCT d) AS importers",
        {"ids": [t["id"] for t in top]})}
    return [dict(t, **{k2: v for k2, v in info.get(t["id"], {}).items() if k2 != "id"}) for t in top]


def _ft_query(text: str) -> str:
    import re
    words = [w for w in re.findall(r"[A-Za-z0-9]+", text) if w.upper() not in ("AND", "OR", "NOT")]
    return " OR ".join(words)
