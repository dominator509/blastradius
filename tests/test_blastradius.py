import json

import pytest

from blastradius import cli, graph
from blastradius.scan import scan_repo


@pytest.fixture()
def conn(repo):
    c = graph.open_store(":memory:")
    graph.load(c, scan_repo(repo))
    yield c
    c.close()


def test_scan_finds_modules_imports_calls(repo):
    s = scan_repo(repo)
    names = {m["name"] for m in s.modules}
    assert {"shop", "shop.money", "shop.cart", "shop.checkout"} <= names
    assert {"src": "shop.cart", "dst": "shop.money"} == {k: v for k, v in s.imports[0].items() if k != "line"} or any(
        i["src"] == "shop.cart" and i["dst"] == "shop.money" for i in s.imports)
    assert any(c["src"] == "shop.cart:total" and c["dst"] == "shop.money:cents" for c in s.calls)
    assert any(c["src"] == "shop.checkout:pay" and c["dst"] == "shop.cart:total" for c in s.calls)  # module.attr call


def test_git_history_has_no_author_data(repo):
    s = scan_repo(repo)
    assert s.commits and all(set(c) == {"sha", "ts", "files"} for c in s.commits)


def test_impact_is_transitive_with_distance(conn):
    r = graph.impact(conn, "shop.money")
    d = {x["module"]: x["distance"] for x in r["dependents"]}
    assert d["shop.cart"] == 1 and d["shop.tax"] == 1
    assert d["shop.checkout"] == 2 and d["shop.report"] == 3


def test_hidden_coupling_found_from_git(conn):
    r = graph.impact(conn, "shop.money")
    partners = {p["module"]: p["commits"] for p in r["co_change_partners"]}
    assert partners["shop.report"] >= 3
    # report depends on money transitively, so it is not hidden; loop modules are not coupled at all
    assert "shop.loop_a" not in partners


def test_check_gate(conn):
    ok = graph.check(conn, ["shop/money.py"], max_radius=10)
    assert ok["ok"] and ok["radius"] == 4
    bad = graph.check(conn, ["shop/money.py"], max_radius=2)
    assert not bad["ok"]
    assert graph.check(conn, ["nope.py"])["unknown"] == ["nope.py"]


def test_cycles(conn):
    assert [r["module"] for r in graph.cycles(conn)] == ["shop.loop_a", "shop.loop_b"]


def test_hubs_order(conn):
    assert graph.hubs(conn, 1)[0]["module"] == "shop.money"


def test_dead_symbols(conn):
    dead = {r["symbol"] for r in graph.dead_symbols(conn)}
    assert "shop.money:unused_helper" in dead and "shop.money:cents" not in dead


def test_path(conn):
    p = graph.path(conn, "shop.report", "shop.money")
    assert p[0] == "shop.report" and p[-1] == "shop.money" and len(p) == 4
    assert graph.path(conn, "shop.money", "shop.report") is None


def test_full_text_search(conn):
    r = graph.search(conn, "tax")
    assert r["symbols"][0]["symbol"] == "shop.tax:add_tax"
    assert any(m["module"] == "shop.tax" for m in r["modules"])


def test_cli_roundtrip(repo, tmp_path, capsys):
    db = str(tmp_path / "g.rl")
    assert cli.main(["--db", db, "index", repo]) == 0
    assert cli.main(["--db", db, "--json", "check", "shop/money.py", "--max", "1"]) == 1
    out = capsys.readouterr().out
    assert '"ok": false' in out
    assert cli.main(["--db", db, "--json", "impact", "money"]) == 0
    assert cli.main(["--db", db, "mcp-config"]) == 0
    assert "--read-only" in capsys.readouterr().out


def test_hybrid_search_fuses_both_lists_and_hops(conn):
    r = graph.hybrid_search(conn, "add sales tax")
    assert r[0]["id"] == "shop.tax:add_tax"
    assert set(r[0]["from"]) == {"vector", "fulltext"}
    assert r[0]["module"] == "shop.tax" and r[0]["importers"] == 1


def test_hybrid_finds_by_word_pieces_when_fulltext_misses(conn):
    # "checkouts" is not a term in the index, the trigram vector still lands on checkout
    r = graph.hybrid_search(conn, "checkouts")
    assert any(x["module"] == "shop.checkout" for x in r)


def test_import_kinds_and_cycle_semantics(tmp_path):
    from blastradius import scan as sc
    root = tmp_path / "p"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg/__init__.py").write_text("")
    (root / "pkg/a.py").write_text("from pkg import b\n")
    (root / "pkg/b.py").write_text("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pkg import a\n\ndef f():\n    from pkg import c\n")
    (root / "pkg/c.py").write_text("x = 1\n")
    s = sc.scan_repo(str(root), git=False)
    kinds = {(i["src"], i["dst"]): i["kind"] for i in s.imports}
    assert kinds[("pkg.a", "pkg.b")] == "eager"
    assert kinds[("pkg.b", "pkg.a")] == "typing"
    assert kinds[("pkg.b", "pkg.c")] == "lazy"
    c = graph.open_store(":memory:")
    graph.load(c, s)
    assert graph.cycles(c) == []                       # the only cycle is typing-only
    assert [r["module"] for r in graph.cycles(c, include_lazy=True)] == ["pkg.a", "pkg.b"]


def test_check_resolves_prefixed_paths(conn):
    assert graph.check(conn, ["src/shop/money.py"])["changed"] == ["shop.money"]


def test_hidden_coupling_ignores_direct_dependencies(tmp_path):
    """a imports b, and they change together: that is visible coupling, not hidden."""
    import subprocess
    root = tmp_path / "r"
    (root / "p").mkdir(parents=True)
    (root / "p/__init__.py").write_text("")
    (root / "p/a.py").write_text("from p import b\n")
    (root / "p/b.py").write_text("x = 1\n")
    (root / "p/c.py").write_text("y = 1\n")
    g = ["git", "-c", "user.name=d", "-c", "user.email=d@example.invalid", "-C", str(root)]
    subprocess.run(g + ["init", "-q"], check=True)
    subprocess.run(g + ["add", "-A"], check=True)
    subprocess.run(g + ["commit", "-q", "-m", "i"], check=True)
    for i in range(3):
        for f in ("a", "b", "c"):
            with open(root / "p" / f"{f}.py", "a") as fh:
                fh.write(f"# {i}\n")
        subprocess.run(g + ["commit", "-q", "-am", f"t{i}"], check=True)
    c = graph.open_store(":memory:")
    graph.load(c, scan_repo(str(root)))
    hidden = {x["module"] for x in graph.impact(c, "p.a")["hidden_coupling"]}
    assert hidden == {"p.c"}           # p.b is a direct dependency of p.a, so not hidden


def test_dotted_import_does_not_alias_top_package(tmp_path):
    root = tmp_path / "d"
    (root / "a").mkdir(parents=True)
    (root / "a/__init__.py").write_text("def foo():\n    return 1\n")
    (root / "a/b.py").write_text("def foo():\n    return 2\n")
    (root / "m.py").write_text("import a.b\nimport a\n\ndef run():\n    return a.foo()\n")
    s = scan_repo(str(root), git=False)
    assert {"src": "m:run", "dst": "a:foo"} in s.calls and {"src": "m:run", "dst": "a.b:foo"} not in s.calls


def test_overdeep_relative_import_is_ignored(tmp_path):
    root = tmp_path / "o"
    (root / "p").mkdir(parents=True)
    (root / "p/__init__.py").write_text("")
    (root / "p/x.py").write_text("from ... import nothing\n")
    (root / "p/y.py").write_text("y = 1\n")
    assert scan_repo(str(root), git=False).imports == []


def test_rebuild_is_atomic(repo, tmp_path):
    db = str(tmp_path / "keep.rl")
    graph.rebuild(db, scan_repo(repo))
    c1 = graph.open_store(db, must_exist=True)
    before = graph.counts(c1)
    c1.close()
    bad = scan_repo(repo)
    bad.calls.append({"src": object(), "dst": "y"})   # an unbindable parameter makes the load fail midway
    with pytest.raises(Exception):
        graph.rebuild(db, bad)
    c2 = graph.open_store(db, must_exist=True)
    assert graph.counts(c2) == before
    c2.close()
    assert not (tmp_path / "keep.tmp.rl").exists()


def test_missing_store_and_unmatched_files_exit_nonzero(repo, tmp_path, capsys):
    assert cli.main(["--db", str(tmp_path / "none.rl"), "stats"]) == 2
    assert not (tmp_path / "none.rl").exists()
    db = str(tmp_path / "g.rl")
    cli.main(["--db", db, "index", repo])
    assert cli.main(["--db", db, "check", "typo.py"]) == 2


def test_search_survives_punctuation(conn):
    assert graph.search(conn, "!!! ((")["symbols"] == []
    assert graph.search(conn, "tax()")["symbols"][0]["symbol"] == "shop.tax:add_tax"


def test_git_diff_docs_only_is_ok(repo, tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "g.rl")
    cli.main(["--db", db, "index", repo])
    monkeypatch.setattr(cli, "_git_diff_files", lambda ref: [])
    assert cli.main(["--db", db, "check", "--git-diff", "main"]) == 0
    assert "no Python files changed" in capsys.readouterr().out


def test_index_missing_repo_keeps_store(repo, tmp_path):
    db = str(tmp_path / "g.rl")
    cli.main(["--db", db, "index", repo])
    assert cli.main(["--db", db, "index", str(tmp_path / "nope")]) == 2
    c = graph.open_store(db, must_exist=True)
    assert graph.counts(c)["modules"] > 0
    c.close()


def test_search_reserved_words_and_cycle_depth(conn):
    assert graph.search(conn, "tax AND")["symbols"] is not None
    assert graph.hybrid_search(conn, "tax AND") is not None
