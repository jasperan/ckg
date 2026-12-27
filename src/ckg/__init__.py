"""CKG: which code a task touches, and what a change affects.

ckg.graph      source files and git history → a graph of files and symbols
ckg.retrieval  text and graph ranking; tests, callers and co-changes
ckg.storage    the graph as a SQL property graph in Oracle AI Database
ckg.context    the structure map given to agents
ckg.report     impact and symbol reports
ckg.mcp, ckg.cli  the ways to call it
"""

__version__ = "0.4.0"
