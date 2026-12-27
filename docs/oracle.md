# Oracle AI Database

Optional. ckg keeps its graph in a local file and does everything in memory. With Oracle AI Database it
also stores the graph as a SQL property graph, which gives you:

- **Your own questions in SQL.** Callers at any distance, across projects, joined with your other tables.
- **One place for many projects.** Each project is a *domain* in the same tables.
- **A graph without a checkout.** `ckg query` reads it from the database when there is no local file.

The ranking is the same either way: Oracle finds the files within reach of the best matches with
`GRAPH_TABLE … MATCH`, and ckg ranks them. It is not faster than memory for a single project.

## Setup

Any Oracle AI Database 23ai or later. The free container:

```bash
docker run -d --name ckg-oracle -p 1521:1521 \
  -e ORACLE_PASSWORD=change_me -e APP_USER=ckg -e APP_USER_PASSWORD=change_me_too \
  gvenzl/oracle-free:latest

export CKG_ORACLE_DSN=localhost:1521/FREEPDB1 CKG_ORACLE_USER=ckg CKG_ORACLE_PASSWORD=change_me_too
ckg load . --domain myapp
ckg oracle-status
```

The user needs `CREATE TABLE` and `CREATE PROPERTY GRAPH`, both in the `RESOURCE` role. `ckg load` creates
the tables and the graph, and replaces a domain in one transaction: a failed load leaves the previous graph
in place. Run it again after changes; the local cache refreshes itself, the database does not.

With the variables set, `ckg map`, `ckg query` and the MCP server use the database. If it cannot be reached
within `CKG_ORACLE_CONNECT_TIMEOUT` seconds they say so on stderr and continue in memory.

## Queries

The graph is `ckg_code_graph`. Vertices have `id` and `domain`, edges `kind` and `domain`. An id is
`file:path` or `sym:path::Qualified.name`; a kind is `contains`, `import`, `call`, `possible_call`, `reference`,
`extends`, `override` or `co_edit`. The description of a vertex is in the table `MEMORY_GRAPH_NODES`.

What can reach a function in up to three calls:

```sql
SELECT DISTINCT caller
FROM GRAPH_TABLE (ckg_code_graph
  MATCH (a) -[c]->{1,3} (b)
  WHERE b.domain = 'flask' AND b.id = 'sym:src/flask/sessions.py::SessionInterface.save_session'
  COLUMNS (a.id AS caller, LISTAGG(c.kind, ',') AS kinds))
WHERE REGEXP_LIKE(kinds, '^call(,call)*$')
ORDER BY caller;
```

```text
sym:src/flask/app.py::Flask.finalize_request
sym:src/flask/app.py::Flask.full_dispatch_request
sym:src/flask/app.py::Flask.handle_exception
sym:src/flask/app.py::Flask.process_response
```

Code that calls a base class and may run a subclass:

```sql
SELECT caller, runs
FROM GRAPH_TABLE (ckg_code_graph
  MATCH (a) -[c]-> (base) <-[o]- (b)
  WHERE a.domain = 'flask' AND c.kind = 'call' AND o.kind = 'override'
  COLUMNS (a.id AS caller, b.id AS runs));
```

The functions most depended on:

```sql
SELECT callee, COUNT(*) AS callers
FROM GRAPH_TABLE (ckg_code_graph
  MATCH (a) -[c]-> (b)
  WHERE a.domain = 'flask' AND c.kind = 'call'
  COLUMNS (b.id AS callee))
GROUP BY callee ORDER BY callers DESC FETCH FIRST 5 ROWS ONLY;
```

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CKG_ORACLE_DSN` | | `host:port/service`; unset means no database |
| `CKG_ORACLE_USER`, `CKG_ORACLE_PASSWORD` | `dmuser`, a demo password | Credentials. The default password is used for local databases only |
| `CKG_ORACLE_DOMAIN` | `default` | The stored project to use, 32 bytes at most |
| `CKG_ORACLE_GRAPH`, `CKG_ORACLE_TABLE_PREFIX` | `ckg_code_graph`, `MEMORY_GRAPH` | Object names |
| `CKG_ORACLE_CONNECT_TIMEOUT` | `3` | Seconds before falling back to memory |
| `CKG_ORACLE_POOL_MIN`, `CKG_ORACLE_POOL_MAX` | `1`, `4` | Connection pool |
