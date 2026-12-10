# blastradius

**Before you change a file, ask the graph what it will break.**

blastradius turns a Python repo into a property graph in [Relate](https://relatedb.ai) (the embedded Cypher graph
database) and answers the questions an agent or a reviewer needs before a change:

- **What breaks?** Transitive importers with distance, and cross-module callers of the symbols in that file.
- **What is secretly coupled?** Files that keep changing together in git history but have no import path between them.
- **Where is it?** Hybrid search (vector + full-text, fused by reciprocal rank) that also returns how many modules import each hit.
- **Is this change safe to merge?** `blastradius check` returns exit code 1 when a diff's blast radius is over a limit, so it works as a CI gate.

Everything lives in one `.rl` file. No server, no API key, no network. An agent connects to the same file over MCP, read-only.

## How it uses Relate

- **Mode: single file.** The whole graph lives in one `.rl` file (default `graph.rl`), created by `blastradius index <repo>`. It is not committed: it is generated from your repo in well under a second.
- **Why single file:** no server and no setup. A CI job, a laptop or an agent opens the same file. The rebuild writes a temp `.rl` and swaps it in with `os.replace` only after the load transaction commits.
- **Relate runs in the code:** `blastradius/graph.py` opens the store with `relate.connect`, loads nodes and edges in one transaction, and every command is a Cypher query (`shortestPath`, `NOT EXISTS`, `SEARCH ... FULLTEXT INDEX`, `SEARCH ... VECTOR INDEX`). Tests run against a real Relate store.

## Why a graph

An import list tells you one hop. The question that matters is the closure: who imports the importers, who calls into
this module, and which files move together in history. Those are paths over one connected structure, so they are short
Cypher statements instead of loops in application code.

| Question | Relate feature used |
|---|---|
| Who breaks if `click.types` changes? | `shortestPath` over `IMPORTS*1..8`; a multi-file `check` is one `UNWIND` query returning the shortest distance per affected module |
| Import cycles | variable-length path back to the start node, filtered by edge property (`kind = 'eager'`) |
| Files that change together | co-change edges **derived inside the graph** from `(:Commit)-[:TOUCHED]->(:Module)` with one `count()`; hidden coupling is a `NOT EXISTS` path test in both directions |
| Dead code | `NOT EXISTS { MATCH (:Symbol)-[:CALLS]->(s) }` |
| Find a symbol by words or by sense | `SEARCH ... FULLTEXT INDEX` + `SEARCH ... VECTOR INDEX`, fused by RRF, then one graph hop for importer counts |
| Let an agent ask anything | `relate serve --mcp stdio --read-only` over the same store |
| Safe, atomic rebuild | the new graph is loaded in one transaction into a temp `.rl` file and swapped in only after it commits, so a failed run keeps the old store |

## Graph model

```
(:Module {name, path, loc, doc})-[:IMPORTS {line, kind: eager|lazy|typing}]->(:Module)
(:Module)-[:DEFINES]->(:Symbol {id, name, kind, module, line, doc, embedding})
(:Symbol)-[:CALLS]->(:Symbol)
(:Commit {sha, ts})-[:TOUCHED]->(:Module)
(:Module)-[:CO_CHANGES {n}]->(:Module)      -- derived, n >= 2 shared commits
```

Commits store a short hash and a timestamp only. Author names and emails are never read.
Import `kind` separates top-level imports from imports inside functions (`lazy`) and under `if TYPE_CHECKING` (`typing`),
so cycle detection reports real startup cycles, not the deliberate ones.

## Install and run

```bash
pip install relate-db          # the engine is in the package, no separate install
pip install -e .               # from this repo, adds the blastradius command
blastradius --db graph.rl index path/to/repo     # path/to/repo can be any Python project
blastradius --db graph.rl hubs
blastradius --db graph.rl impact mypkg.module
blastradius --db graph.rl check src/mypkg/module.py other.py --max 10   # exit 1 if radius > 10, exit 2 if no file matched
blastradius --db graph.rl check --git-diff origin/main --max 10          # the same for a pull request
blastradius --db graph.rl cycles               # add --all for lazy and typing imports
blastradius --db graph.rl dead
blastradius --db graph.rl path pkg.a pkg.b
blastradius --db graph.rl find "parse command line options"
blastradius --db graph.rl search tax           # raw full-text
blastradius --db graph.rl mcp-config           # paste into your agent's MCP settings
```

Add `--json` for machine output. Python 3.9 or later. Tests: `pip install pytest && pytest -q` (21 tests, under a second).

## A real run: pallets/click

Indexed from a `git clone --depth 400` of `pallets/click` (the `src/` folder, 17 modules). The clone holds 1,101 non-merge
commits (the depth limit counts per branch, so merged side branches add more); 505 of them touch `src/`. Index time 0.27 s:

```
modules: 17  symbols: 212  commits: 505  imports: 61  calls: 232  touched: 821  co_changes: 122
```

Most depended-on modules (`blastradius hubs --limit 5`):

```
module=click.utils  fan_in=9  fan_out=3  loc=673
module=click._compat  fan_in=9  fan_out=1  loc=591
module=click.core  fan_in=8  fan_out=10 loc=4019
module=click.exceptions  fan_in=7  fan_out=4  loc=379
module=click.globals  fan_in=6  fan_out=1  loc=68
```

What breaks if `click/types.py` changes (`blastradius impact click.types`). The `src/` prefix a git diff would carry
resolves to the indexed module too:

```
click.types: 12 module(s) affected
  distance 1 (imports it directly): click, click.core, click.termui
  distance 2 (2 imports away): click.decorators, click.exceptions, click.globals, click.parser, click.shell_completion, click.testing
  distance 3 (3 imports away): click._termui_impl, click.formatting, click.utils
  calls into it from other modules:
    click.types:BoolParamType <- click.core:Option
    click.types:IntRange <- click.core:Option
    click.types:convert_type <- click.core:Option, click.core:Parameter, click.termui:prompt
  changes together with (git): click.core (35), click.utils (17), click.termui (15), click._compat (14), click.exceptions (14)
```

As a gate (`blastradius check src/click/types.py --max 5`): prints `FAIL: radius 12 is over the limit 5` and exits 1.
`blastradius check --git-diff origin/main --max 10` does the same for a whole pull request.

Hidden coupling means two modules change together in git history and neither imports the other, directly or through a
chain. In this slice of click there is one pair: `click` and `click.testing` (5 shared commits).

Eager import cycle (a platform-guarded import, worth a look rather than a bug): `click._compat <-> click._winconsole`.
With `--all`, `click._termui_impl` joins it through a lazy import.

## For agents

```bash
blastradius --db graph.rl mcp-config
# {"mcpServers": {"blastradius": {"command": "relate", "args": ["serve", "--mcp", "stdio", "--database", "graph.rl", "--read-only"]}}}
python examples/mcp_demo.py graph.rl click.types
```

The demo starts the Relate MCP server, lists its tools (`read_cypher`, `get_schema`), runs a blast-radius query, then
tries a `DETACH DELETE` and shows the server refuses it. The store is opened `--read-only`, so an agent can explore the
graph freely and cannot change it. [docs/AGENT_QUERIES.md](docs/AGENT_QUERIES.md) has ready-to-use Cypher for agents.

## Honest limits

- Python only. Imports and calls are resolved statically by name: dynamic imports, `getattr` calls and method calls on
  instances are not followed. Calls to methods are attributed to the enclosing top-level symbol only when the target is a
  module-level name.
- The hybrid search embedder is a dependency-free hash of words and character trigrams (`blastradius/embed.py`). It
  measures shared words and word pieces, not meaning. It exists so vector search works with no model or key. Replace
  `embed()` with a real embedding model and the index, query and fusion code stay the same.
- Co-change needs git history. Commits touching more than 30 indexed files are skipped as bulk edits.
- Re-indexing rebuilds the store from scratch (well under a second on click). The store path must end in `.rl`.
- Cycle detection searches up to 8 import hops. Longer cycles are not reported (deeper searches run out of memory on real repos).
- `dead` is a lead list, not a verdict: calls from outside the repo and uses through decorators or re-exports are not counted, so public API can show up as dead.
- Git history is read for files that exist today. Renames and deleted files are not followed.
- Index from the folder that contains your top-level packages (for a `src/` layout, index `src/`). Otherwise absolute imports will not resolve.
- The click numbers are from a shallow clone at one point in time, so rerunning on today's click gives slightly different counts.
- Test files and anything outside the indexed folder are reported as "not in the index" by `check`.

## AI-assisted development

This project was built with AI assistance: the code, tests and docs were drafted by an AI coding agent, then reviewed by a second AI
model (Gemini and Grok) whose bug reports were fixed and are covered by tests. All 21 tests pass and the click numbers above come from the
commands shown.

## License

All rights reserved. See [LICENSE](LICENSE). The source is public to be read and judged, not reused.
