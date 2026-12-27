"""Tests for ckg.graph.builder: validation and the derived indexes of CodeGraph."""

import pytest

from ckg.graph.builder import CodeGraph, build_graph, validate_graph
from ckg.graph.parser import SCHEMA_VERSION


class TestValidateGraph:
    @pytest.mark.parametrize(
        "data",
        [
            [],
            {"nodes": []},
            {"nodes": {"a": "text"}},
            {"nodes": {"a": {"text": 3}}},
            {"nodes": {}, "edges": "x"},
            {"nodes": {}, "edges": [{"src": "a"}]},
            {"nodes": {}, "edges": [{"src": "a", "dst": "b", "kind": 1}]},
            {"nodes": {}, "edges": [{"src": "a", "dst": "b", "kind": "k", "weight": "3"}]},
            {"nodes": {}, "edges": [], "meta": []},
            {"nodes": {"a": {"text": "x", "line": "12"}}, "edges": []},
            {"nodes": {"a": {"text": "x", "line": True}}, "edges": []},
            {"nodes": {"a": {"text": "x", "line": -1}}, "edges": []},
            {"nodes": {"a": {"text": "x", "commits": -1}}, "edges": []},
            {"nodes": {"a": {"text": "x", "lang": 3}}, "edges": []},
            {"nodes": {}, "edges": [], "sem": []},
        ],
    )
    def test_malformed_graphs_are_rejected(self, data):
        with pytest.raises(ValueError, match="invalid ckg graph"):
            validate_graph(data)


class TestBuildGraph:
    def test_schema_and_index_are_recorded(self, sample_pkg_path):
        graph = build_graph(sample_pkg_path, pkg_root="x")
        assert graph["meta"]["schema"] == SCHEMA_VERSION
        assert graph["lex"]["n"] == graph["meta"]["n_files"]

    def test_parallel_parse_gives_the_same_graph(self, tmp_path, monkeypatch):
        import ckg.graph.parser as parser

        for i in range(120):
            (tmp_path / f"m{i}.py").write_text(f"from m{(i + 1) % 120} import f as g\ndef f(): g()\n")
        monkeypatch.setattr(parser, "_PARALLEL_MIN_FILES", 100)
        assert build_graph(tmp_path, pkg_root="p", jobs=2) == build_graph(tmp_path, pkg_root="p")


class TestCodeGraph:
    def test_symbol_edges_are_lifted_to_files(self, sample_cg):
        link = sample_cg.links["file:core.py"]["file:utils/db.py"]
        assert (link.imports, link.imported_by, link.co_edits) == (1, 0, 1) and link.calls > 0
        back = sample_cg.links["file:utils/db.py"]["file:core.py"]
        assert (back.imports, back.imported_by, back.called_by) == (0, 1, link.calls)

    def test_unknown_edge_kinds_are_ignored(self):
        nodes = {"file:a.py": {"text": ""}, "file:b.py": {"text": ""}}
        edges = [{"src": "file:a.py", "dst": "file:b.py", "kind": "haunts"}]
        assert CodeGraph.from_dict({"nodes": nodes, "edges": edges}).links == {}

    def test_callers_include_files_importing_the_name(self, sample_cg):
        callers = sample_cg.callers["sym:utils/helpers.py::validate_email"]
        assert "sym:core.py::process_order" in callers and "file:core.py" in callers

    def test_affinity_discounts_files_that_always_change(self):
        nodes = {
            "file:a.py": {"text": "", "commits": 4},
            "file:pair.py": {"text": "", "commits": 4},
            "file:changelog.py": {"text": "", "commits": 400},
        }
        edges = [
            {"src": "file:a.py", "dst": "file:pair.py", "kind": "co_edit", "weight": 3},
            {"src": "file:a.py", "dst": "file:changelog.py", "kind": "co_edit", "weight": 4},
        ]
        graph = CodeGraph.from_dict({"nodes": nodes, "edges": edges})
        assert graph.co_edit_affinity("file:a.py", "file:pair.py") == pytest.approx(0.75 * 3 / 4)
        assert graph.co_edit_affinity("file:a.py", "file:changelog.py") == pytest.approx(0.1 * 4 / 5)
        assert graph.co_edit_affinity("file:pair.py", "file:changelog.py") == 0.0
