"""Code graph construction: source trees and git history → a typed graph.

Edge kinds:
  contains — file contains a symbol
  import   — file imports a file, or a symbol by name
  call     — a symbol (or a file, at module level) calls a symbol
  co_edit  — two files changed together in git history (undirected, weighted)
"""

from ckg.graph.builder import CodeGraph, build_graph
from ckg.graph.parser import parse_tree
from ckg.graph.structure_map import render_structure_map

__all__ = ["CodeGraph", "build_graph", "parse_tree", "render_structure_map"]
