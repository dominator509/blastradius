# Cypher for agents

Open the store read-only (`relate serve --mcp stdio --database graph.rl --read-only`) and call `read_cypher` with these.
Always bind values as parameters, and keep a `LIMIT` on anything that is not an aggregate.

Blast radius of a module, nearest first:
```cypher
MATCH p = shortestPath((x:Module)-[:IMPORTS*1..8]->(t:Module {name: $n}))
WHERE x.name <> $n
RETURN x.name AS module, length(p) AS distance ORDER BY distance, module LIMIT 100
```

Files that change with it but are not connected by imports (hidden coupling):
```cypher
MATCH (t:Module {name: $n})-[r:CO_CHANGES]-(o:Module)
WHERE NOT EXISTS { MATCH (o)-[:IMPORTS*1..8]->(t) } AND NOT EXISTS { MATCH (t)-[:IMPORTS*1..8]->(o) }
RETURN o.name AS module, r.n AS shared_commits ORDER BY shared_commits DESC LIMIT 20
```

Who calls into this module from elsewhere:
```cypher
MATCH (a:Symbol)-[:CALLS]->(b:Symbol {module: $n}) WHERE a.module <> $n
RETURN a.id AS caller, b.id AS callee ORDER BY caller LIMIT 50
```

Import chain between two modules:
```cypher
MATCH p = shortestPath((x:Module {name: $a})-[:IMPORTS*1..12]->(y:Module {name: $b}))
RETURN [n IN nodes(p) | n.name] AS chain
```

Real startup cycles (eager imports only):
```cypher
MATCH p = (a:Module)-[:IMPORTS*1..6]->(a) WITH a, relationships(p) AS rels
WHERE ALL(r IN rels WHERE r.kind = 'eager') RETURN DISTINCT a.name ORDER BY a.name
```

Biggest modules nobody imports (candidates to delete or entry points):
```cypher
MATCH (m:Module) WHERE NOT EXISTS { MATCH (:Module)-[:IMPORTS]->(m) } RETURN m.name, m.loc ORDER BY m.loc DESC LIMIT 20
```

Ask the graph for its own shape first: `get_schema` (MCP tool) or `CALL db.schema.visualization()`.
