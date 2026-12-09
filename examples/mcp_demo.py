"""An agent's-eye view: ask the graph over MCP, read-only.

    blastradius --db graph.rl index path/to/repo
    python examples/mcp_demo.py graph.rl click.types

Starts `relate serve --mcp stdio --read-only`, lists its tools, runs one
blast-radius query through `read_cypher`, then proves a write is refused.
"""
import json
import subprocess
import sys

db, module = (sys.argv + ["graph.rl", "click.types"])[1:3]
p = subprocess.Popen(["relate", "serve", "--mcp", "stdio", "--database", db, "--read-only"],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
_id = 0


def rpc(method, params=None, notify=False):
    global _id
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notify:
        _id += 1
        msg["id"] = _id
    p.stdin.write(json.dumps(msg) + "\n")
    p.stdin.flush()
    return None if notify else json.loads(p.stdout.readline())


rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "demo", "version": "0"}})
rpc("notifications/initialized", notify=True)
print("tools:", [t["name"] for t in rpc("tools/list")["result"]["tools"]])

IMPACT = ("MATCH p = shortestPath((x:Module)-[:IMPORTS*1..8]->(t:Module {name: $n})) WHERE x.name <> $n "
          "RETURN x.name AS module, length(p) AS distance ORDER BY distance, module LIMIT 5")
r = rpc("tools/call", {"name": "read_cypher", "arguments": {"statement": IMPACT, "parameters": {"n": module}}})
print("impact of", module, "->", r["result"]["content"][0]["text"][:400])

w = rpc("tools/call", {"name": "read_cypher", "arguments": {"statement": "MATCH (m:Module) DETACH DELETE m"}})
res = w.get("result", {})
print("write attempt refused:", bool(res.get("isError")) or "error" in w)
p.terminate()
