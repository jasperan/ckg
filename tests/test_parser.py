"""Tests for ckg.graph.parser — AST-based code graph parsing."""

import json

import pytest

from ckg.graph.discovery import is_runnable_test, is_test_path, source_files
from ckg.graph.facts import summary
from ckg.graph.history import detect_co_edits
from ckg.graph.parser import parse_tree
from tests.conftest import commit_all, git, write_files


def _edges(graph: dict, kind: str) -> set[tuple[str, str]]:
    return {(e["src"], e["dst"]) for e in graph["edges"] if e["kind"] == kind}


def _calls(tmp_path, files: dict[str, str], kind: str = "call") -> set[tuple[str, str]]:
    write_files(tmp_path, files)
    return _edges(parse_tree(tmp_path, pkg_root="proj"), kind)


class TestParseTree:
    """End-to-end parsing of the sample project fixture."""

    def test_files_and_symbols_become_nodes(self, sample_graph):
        nodes = sample_graph["nodes"]
        assert {"file:core.py", "file:utils/db.py", "file:utils/helpers.py"} <= set(nodes)
        assert {
            "sym:core.py::process_order",
            "sym:core.py::OrderValidator",
            "sym:core.py::OrderValidator.validate",
            "sym:utils/db.py::DatabaseConnection.open",
        } <= set(nodes)

    def test_import_edges(self, sample_graph):
        between_files = {(a, b) for a, b in _edges(sample_graph, "import") if b.startswith("file:")}
        assert between_files == {
            ("file:core.py", "file:utils/db.py"),
            ("file:core.py", "file:utils/helpers.py"),
            ("file:utils/db.py", "file:utils/helpers.py"),
        }

    def test_every_symbol_is_contained_by_its_file(self, sample_graph):
        contains = _edges(sample_graph, "contains")
        syms = [nid for nid in sample_graph["nodes"] if nid.startswith("sym:")]
        assert syms
        for sid in syms:
            assert ("file:" + sid[4:].split("::")[0], sid) in contains

    def test_meta_counts(self, sample_graph):
        meta = sample_graph["meta"]
        assert meta["pkg_root"] == "sample_pkg"
        assert meta["n_files"] == 5
        assert meta["n_nodes"] == len(sample_graph["nodes"])
        assert meta["n_edges"] == len(sample_graph["edges"])

    def test_every_edge_endpoint_is_a_node(self, sample_graph):
        nodes = sample_graph["nodes"]
        for e in sample_graph["edges"]:
            assert e["src"] in nodes and e["dst"] in nodes, e

    def test_parse_nonexistent_tree_raises(self):
        with pytest.raises(FileNotFoundError):
            parse_tree("/nonexistent/path", pkg_root="test")

    def test_output_is_identical_across_runs(self, sample_pkg_path):
        first = parse_tree(sample_pkg_path, pkg_root="sample_pkg")
        second = parse_tree(sample_pkg_path, pkg_root="sample_pkg")
        assert json.dumps(first) == json.dumps(second)


class TestNodeText:
    def test_symbol_text_is_signature_and_first_doc_line(self, sample_graph):
        text = sample_graph["nodes"]["sym:core.py::process_order"]["text"]
        assert text == (
            "def process_order(customer_email: str, items: list[dict]) -> dict. "
            "Process an order from a customer."
        )

    def test_file_text_is_the_module_docstring(self, sample_graph):
        assert sample_graph["nodes"]["file:core.py"]["text"] == "Sample package for CKG testing."

    def test_symbol_nodes_carry_line_signature_and_doc(self, sample_graph):
        node = sample_graph["nodes"]["sym:core.py::OrderValidator.validate"]
        assert node["line"] == 46
        assert node["signature"] == "def validate(self, items: list[dict]) -> bool"
        assert node["doc"] == "Check if an order meets constraints."
        assert node["text"].startswith(node["signature"])
        cls = sample_graph["nodes"]["sym:core.py::OrderValidator"]
        assert cls["line"] == 40 and cls["signature"] == "class OrderValidator"

    def test_signature_keeps_every_kind_of_parameter(self, tmp_path):
        write_files(tmp_path, {"m.py": "async def f(a, /, b, *args, c, d=1, **kw): pass\n"})
        text = parse_tree(tmp_path, pkg_root="p")["nodes"]["sym:m.py::f"]["text"]
        assert text == "async def f(a, /, b, *args, c, d=1, **kw)"

    def test_string_literals_never_reach_node_text(self, tmp_path):
        write_files(
            tmp_path,
            {
                "config.py": (
                    'API_KEY = "sk-live-4f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c"\n'
                    'DB_URL = "postgres://admin:hunter2@db.internal:5432/prod"\n'
                    "def load():\n    return API_KEY\n"
                ),
            },
        )
        dumped = json.dumps(parse_tree(tmp_path, pkg_root="p"))
        assert "sk-live" not in dumped and "hunter2" not in dumped


class TestCallResolution:
    def test_calls_resolve_through_imports(self, sample_graph):
        calls = _edges(sample_graph, "call")
        assert ("sym:core.py::process_order", "sym:utils/helpers.py::validate_email") in calls
        assert ("sym:core.py::_save_order", "sym:utils/db.py::query_db") in calls
        assert not any(src == "sym:core.py::validate_email" for src, _ in calls)

    def test_class_does_not_own_its_methods_calls(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "m.py": "def helper():\n    pass\n\nclass K:\n    def run(self):\n        helper()\n",
            },
        )
        assert calls == {("sym:m.py::K.run", "sym:m.py::helper")}

    def test_aliased_import_is_followed(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "util.py": "def helper(): pass\n",
                "main.py": "from util import helper as h\ndef go():\n    h()\n",
            },
        )
        assert calls == {("sym:main.py::go", "sym:util.py::helper")}

    def test_module_attribute_call(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/tools.py": "def build(): pass\n",
                "a.py": "import pkg.tools\ndef go():\n    pkg.tools.build()\n",
                "b.py": "from pkg import tools as t\ndef go():\n    t.build()\n",
            },
        )
        assert calls == {
            ("sym:a.py::go", "sym:pkg/tools.py::build"),
            ("sym:b.py::go", "sym:pkg/tools.py::build"),
        }

    def test_same_named_methods_elsewhere_are_not_linked(self, tmp_path):
        """A method call on a value of unknown type must not fan out to every
        method of that name in the tree."""
        calls = _calls(
            tmp_path,
            {
                "shapes.py": "class Circle:\n    def draw(self): pass\n",
                "render.py": "class Renderer:\n    def draw(self): pass\n",
                "main.py": "def paint(obj, cache):\n    obj.draw()\n    cache.get('k')\n",
            },
        )
        assert calls == set()

    def test_ambiguous_method_among_imports_is_not_guessed(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "models.py": (
                    "class User:\n    def save(self): pass\nclass Order:\n    def save(self): pass\n"
                ),
                "main.py": "from models import User, Order\ndef go(u):\n    u.save()\n",
            },
        )
        assert calls == set()

    MODELS = "class User:\n    def deactivate(self): pass\n"

    def test_the_only_method_within_reach_is_a_possible_call(self, tmp_path):
        files = {
            "models.py": self.MODELS,
            "main.py": "from models import User\ndef go(u):\n    u.deactivate()\n",
        }
        assert _calls(tmp_path, files) == set()
        possible = _calls(tmp_path, files, "possible_call")
        assert possible == {("sym:main.py::go", "sym:models.py::User.deactivate")}

    def test_a_method_and_its_overrides_are_one_candidate(self, tmp_path):
        files = {
            "store.py": (
                "class Store:\n    def persist(self): ...\nclass Disk(Store):\n    def persist(self): ...\n"
                "class Fast(Disk):\n    def persist(self): ...\n"
            ),
            "app.py": "from store import Fast\ndef go(app):\n    app.backend.persist(1)\n",
        }
        assert _calls(tmp_path, files, "possible_call") == {("sym:app.py::go", "sym:store.py::Store.persist")}

    @pytest.mark.parametrize(
        "body",
        [
            "def go(u):\n    u.start()\n",  # a builtin's method name
            "client = Client()\ndef go():\n    client.deactivate()\n",  # a class from outside the tree
            "def go():\n    class T(Task):\n        def f(self): self.deactivate()\n",  # another self
        ],
    )
    def test_known_strangers_are_not_linked(self, tmp_path, body):
        models = self.MODELS + "    def start(self): pass\n"
        files = {
            "models.py": models,
            "main.py": f"from vendor import Client, Task\nfrom models import User\n{body}",
        }
        assert _calls(tmp_path, files) == _calls(tmp_path, files, "possible_call") == set()

    @pytest.mark.parametrize(
        "body",
        [
            "def go(helper): helper()",
            "def go():\n    helper = lambda: 1\n    helper()",
            "def go(fs):\n    for helper in fs: helper()",
            "def go():\n    def helper(): pass\n    helper()",
        ],
    )
    def test_local_name_hides_an_imported_one(self, tmp_path, body):
        assert (
            _calls(tmp_path, {"a.py": "def helper(): pass\n", "b.py": f"from a import helper\n{body}\n"})
            == set()
        )

    def test_property_setter_and_getter_are_one_symbol(self, tmp_path):
        source = (
            "def helper(): pass\n\nclass A:\n    @property\n    def size(self):\n        return helper()\n\n"
            "    @size.setter\n    def size(self, v):\n        self._size = v\n"
        )
        write_files(tmp_path, {"a.py": source})
        graph = parse_tree(tmp_path, pkg_root="p")
        node = graph["nodes"]["sym:a.py::A.size"]
        assert (node["signature"], node["line"], node["more"]) == ("def size(self)", 5, [[8, 10]])
        assert ("sym:a.py::A.size", "sym:a.py::helper") in _edges(graph, "call")

    def test_nested_classes_and_conditional_methods_are_symbols(self, tmp_path):
        source = (
            "class A:\n    class Meta:\n        def f(self): self.g()\n        def g(self): pass\n"
            "    if X:\n        def h(self): pass\n"
        )
        assert _calls(tmp_path, {"a.py": source}) == {("sym:a.py::A.Meta.f", "sym:a.py::A.Meta.g")}
        assert "sym:a.py::A.h" in parse_tree(tmp_path, pkg_root="p")["nodes"]

    def test_generic_annotations_name_the_outer_class(self, tmp_path):
        files = {
            "m.py": "class Box:\n    def open(self): pass\n    def unpack(self): pass\n",
            "a.py": (
                "from m import Box\ndef f(b: Box[int], c: Annotated[Box, 1], d: list[Box]):\n"
                "    b.open()\n    c.unpack()\n    d.unpack()\n"
            ),
        }
        assert _calls(tmp_path, files) == {
            ("sym:a.py::f", "sym:m.py::Box.open"),
            ("sym:a.py::f", "sym:m.py::Box.unpack"),
        }

    def test_value_from_an_unknown_call_may_be_a_project_class(self, tmp_path):
        files = {
            "m.py": "class Box:\n    def unpack(self): pass\n",
            "a.py": "from m import Box\ndef f(b):\n    c = b.copy()\n    c.unpack()\n",
        }
        assert _calls(tmp_path, files, "possible_call") == {("sym:a.py::f", "sym:m.py::Box.unpack")}

    def test_uses_without_a_call(self, tmp_path):
        files = {
            "m.py": (
                "class Err(Exception): pass\ndef cb(x): pass\nclass A:\n    @property\n    def size(self): pass\n"
                "    def f(self):\n        return self.size\n"
            ),
            "a.py": (
                "from m import Err, cb, A\ndef g(xs, a: A):\n    try:\n        map(cb, xs)\n"
                "    except Err:\n        return a.size\n"
            ),
        }
        assert _calls(tmp_path, files, "reference") == {
            ("sym:m.py::A.f", "sym:m.py::A.size"),
            ("sym:a.py::g", "sym:m.py::cb"),
            ("sym:a.py::g", "sym:m.py::Err"),
            ("sym:a.py::g", "sym:m.py::A.size"),
        }

    def test_comprehension_and_lambda_names_stay_inside(self, tmp_path):
        files = {"a.py": "def item(): pass\ndef f(xs):\n    item()\n    return [item for item in xs]\n"}
        assert _calls(tmp_path, files) == {("sym:a.py::f", "sym:a.py::item")}
        files = {
            "a.py": "def item(): pass\ndef f(xs):\n    return [item() for item in xs], lambda item: item()\n"
        }
        assert _calls(tmp_path, files) == _calls(tmp_path, files, "reference") == set()

    def test_definitions_in_with_and_for_blocks(self, tmp_path):
        files = {"a.py": "def h(): pass\nwith h():\n    def f(): h()\nfor _ in h():\n    def g(): h()\n"}
        assert _calls(tmp_path, files) == {
            ("file:a.py", "sym:a.py::h"),
            ("sym:a.py::f", "sym:a.py::h"),
            ("sym:a.py::g", "sym:a.py::h"),
        }

    def test_standard_library_beats_a_sibling_file(self, tmp_path):
        write_files(
            tmp_path, {"pkg/__init__.py": "", "pkg/types.py": "", "pkg/a.py": "import types\nimport other\n"}
        )
        write_files(tmp_path, {"pkg/other.py": ""})
        edges = _edges(parse_tree(tmp_path, pkg_root="proj"), "import")
        assert edges == {("file:pkg/a.py", "file:pkg/other.py")}

    def test_call_edges_carry_the_first_line(self, tmp_path):
        write_files(tmp_path, {"a.py": "def f(): pass\n\ndef g():\n    x = 1\n    f()\n    f()\n"})
        edges = parse_tree(tmp_path, pkg_root="p")["edges"]
        assert [e["line"] for e in edges if e["kind"] == "call"] == [5]

    def test_receiver_type_from_constructor_and_annotation(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "models.py": (
                    "class User:\n    def save(self): pass\nclass Order:\n    def save(self): pass\n"
                ),
                "main.py": (
                    "from models import User, Order\n"
                    "def make():\n    u = User()\n    u.save()\n"
                    "def ship(order: Order | None):\n    order.save()\n"
                ),
            },
        )
        assert calls == {
            ("sym:main.py::make", "sym:models.py::User"),
            ("sym:main.py::make", "sym:models.py::User.save"),
            ("sym:main.py::ship", "sym:models.py::Order.save"),
        }

    def test_self_calls_follow_inheritance_across_files(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "base.py": "class Base:\n    def setup(self): pass\n    def run(self): pass\n",
                "child.py": (
                    "from base import Base\n"
                    "class Child(Base):\n"
                    "    def run(self):\n        self.setup()\n        super().run()\n"
                ),
            },
        )
        assert calls == {
            ("sym:child.py::Child.run", "sym:base.py::Base.setup"),
            ("sym:child.py::Child.run", "sym:base.py::Base.run"),
        }

    def test_attribute_typed_in_init(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "db.py": "class Conn:\n    def commit(self): pass\n",
                "repo.py": (
                    "from db import Conn\n"
                    "class Repo:\n"
                    "    def __init__(self):\n        self.conn = Conn()\n"
                    "    def save(self):\n        self.conn.commit()\n"
                ),
            },
        )
        assert ("sym:repo.py::Repo.save", "sym:db.py::Conn.commit") in calls

    def test_third_party_receiver_is_never_linked(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "client.py": "class Client:\n    def request(self): pass\n",
                "main.py": (
                    "import requests\nfrom client import Client\n"
                    "def go():\n    requests.request('GET', 'u')\n"
                ),
            },
        )
        assert calls == set()

    def test_edge_count_stays_linear_in_callers(self, tmp_path):
        files = {}
        for i in range(40):
            files[f"provider_{i}.py"] = f"class P{i}:\n    def run(self): pass\n    def stop(self): pass\n"
            files[f"consumer_{i}.py"] = "def use(thing):\n    thing.run()\n    thing.stop()\n"
        assert _calls(tmp_path, files) == set()


class TestImportResolution:
    def _imports(self, tmp_path, files):
        write_files(tmp_path, files)
        edges = _edges(parse_tree(tmp_path, pkg_root="pkg"), "import")
        return {(a, b) for a, b in edges if b.startswith("file:")}

    def test_relative_imports_resolve(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "__init__.py": "",
                "a.py": "from .b import f\nfrom . import c\n",
                "b.py": "def f(): pass\n",
                "c.py": "",
                "sub/__init__.py": "from ..b import f\n",
            },
        )
        assert ("file:a.py", "file:b.py") in imports
        assert ("file:a.py", "file:c.py") in imports
        assert ("file:sub/__init__.py", "file:b.py") in imports

    def test_tree_as_named_package(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "__init__.py": "",
                "a.py": "from pkg.b import f\nimport pkg.c\n",
                "b.py": "def f(): pass\n",
                "c.py": "",
            },
        )
        assert imports == {("file:a.py", "file:b.py"), ("file:a.py", "file:c.py")}

    def test_absolute_imports_resolve_in_src_layout(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "src/proj/__init__.py": "",
                "src/proj/a.py": "from proj.b import f\nfrom proj import c\n",
                "src/proj/b.py": "def f(): pass\n",
                "src/proj/c.py": "",
            },
        )
        assert ("file:src/proj/a.py", "file:src/proj/b.py") in imports
        assert ("file:src/proj/a.py", "file:src/proj/c.py") in imports

    def test_src_marked_as_package_still_resolves(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "src/__init__.py": "",
                "src/proj/__init__.py": "",
                "src/proj/mod.py": "def f(): pass\n",
                "app.py": "from proj.mod import f\n",
            },
        )
        assert ("file:app.py", "file:src/proj/mod.py") in imports

    def test_namespace_package_without_init(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "ns/__init__.py": "",
                "ns/sub/mod.py": "def f(): pass\n",
                "app.py": "from ns.sub.mod import f\n",
                "other.py": "import mod\n",  # a third-party-looking name: no edge
            },
        )
        assert imports == {("file:app.py", "file:ns/sub/mod.py")}

    def test_relative_import_beyond_top_level_makes_no_edge(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "top.py": "x = 1\n",
                "a/__init__.py": "",
                "a/b/__init__.py": "",
                "a/b/m.py": "from ....top import x\n",
            },
        )
        assert imports == set()

    def test_third_party_import_does_not_match_local_file(self, tmp_path):
        imports = self._imports(
            tmp_path,
            {
                "utils.py": "",
                "path.py": "",
                "app.py": "import os.path\nfrom django.utils import timezone\n",
            },
        )
        assert imports == set()


class TestCoEditDetection:
    def test_pairs_and_counts(self, sample_project_path):
        co_edits = detect_co_edits(sample_project_path).pairs
        assert co_edits == {
            ("sample_pkg/core.py", "sample_pkg/utils/db.py"): 1,
            ("sample_pkg/utils/db.py", "sample_pkg/utils/helpers.py"): 1,
        }

    def test_paths_are_relative_to_a_sub_tree(self, sample_pkg_path):
        assert set(detect_co_edits(sample_pkg_path).pairs) == {
            ("core.py", "utils/db.py"),
            ("utils/db.py", "utils/helpers.py"),
        }

    def test_edges_carry_the_number_of_shared_commits(self, tmp_path):
        write_files(tmp_path, {"a.py": "", "b.py": "", "c.py": ""})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        for i in range(3):
            write_files(tmp_path, {"a.py": f"x = {i}\n", "b.py": f"y = {i}\n"})
            commit_all(tmp_path, f"change {i}")
        graph = parse_tree(tmp_path, pkg_root="p")
        co = [e for e in graph["edges"] if e["kind"] == "co_edit"]
        assert co == [{"src": "file:a.py", "dst": "file:b.py", "kind": "co_edit", "weight": 3}]

    def test_initial_and_bulk_commits_are_ignored(self, tmp_path):
        names = [f"m{i:02d}.py" for i in range(30)]
        write_files(tmp_path, {n: "" for n in names})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial import")
        write_files(tmp_path, {n: "x = 1\n" for n in names})
        commit_all(tmp_path, "reformat everything")
        assert detect_co_edits(tmp_path).pairs == {}

    def test_non_ascii_file_names_are_kept(self, tmp_path):
        write_files(tmp_path, {"café.py": "", "menu.py": ""})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        write_files(tmp_path, {"café.py": "x = 1\n", "menu.py": "y = 1\n"})
        commit_all(tmp_path, "together")
        assert detect_co_edits(tmp_path).pairs == {("café.py", "menu.py"): 1}

    def test_no_git_repository_means_no_co_edits(self, tmp_path):
        write_files(tmp_path, {"a.py": "", "b.py": ""})
        assert detect_co_edits(tmp_path).pairs == {}


class TestPathKinds:
    @pytest.mark.parametrize(
        "path",
        [
            "tests/a.py",
            "pkg/test_x.py",
            "x_test.go",
            "src/a.test.ts",
            "web/__tests__/a.js",
            "src/FooTest.java",
            "conftest.py",
            "lib/testing/util.py",
        ],
    )
    def test_tests_are_recognised(self, path):
        assert is_test_path(path)

    @pytest.mark.parametrize(
        "path", ["contest.py", "src/latest.ts", "attestation/a.py", "protest/x.go", "a/fastest.py"]
    )
    def test_lookalikes_are_not_tests(self, path):
        assert not is_test_path(path)

    @pytest.mark.parametrize(
        "path,expected",
        [
            ("tests/test_a.py", True),
            ("app/tests.py", True),
            ("tests/conftest.py", False),
            ("tests/helpers/factory.py", False),
            ("src/a.spec.tsx", True),
            ("src/__tests__/a.js", True),
            ("test/fixtures/data.js", False),
            ("pkg/x_test.go", True),
        ],
    )
    def test_helpers_are_not_runnable(self, path, expected):
        assert is_runnable_test(path) is expected


class TestFileDiscovery:
    def _names(self, tree):
        return source_files(tree)

    def test_finds_source_files_and_nothing_else(self, tmp_path):
        source = [
            "a.py",
            "b.ts",
            "c.tsx",
            "d.js",
            "e.jsx",
            "f.mjs",
            "g.cjs",
            "h.go",
            "i.rs",
            "j.vue",
            "k.sql",
        ]
        other = ["notes.md", "data.json", "app.min.js", "api_pb2.py", "logo.svg"]
        write_files(tmp_path, dict.fromkeys(source + other, ""))
        assert self._names(tmp_path) == source

    def test_skips_vendored_dirs_below_tree_only(self, tmp_path):
        tree = tmp_path / "venv" / "proj"  # tree itself lives under a 'venv' dir
        write_files(
            tree,
            {
                "a.py": "",
                "node_modules/x/y.py": "",
                ".venv/lib/z.py": "",
                ".git/hooks/h.py": "",
                ".nox/s/n.py": "",
                "pkg/__pycache__/c.py": "",
            },
        )
        assert self._names(tree) == ["a.py"]

    def test_skips_build_output_at_the_top_only(self, tmp_path):
        write_files(
            tmp_path,
            {
                "pkg/mod.py": "",
                "build/lib/pkg/mod.py": "",
                "dist/pkg/mod.py": "",
                "pkg/build/steps.py": "",
            },
        )
        assert self._names(tmp_path) == ["pkg/build/steps.py", "pkg/mod.py"]

    def test_skips_a_virtualenv_under_any_name(self, tmp_path):
        write_files(tmp_path, {"a.py": "", "myenv/pyvenv.cfg": "", "myenv/lib/site.py": ""})
        assert self._names(tmp_path) == ["a.py"]

    def test_honours_gitignore_inside_a_repository(self, tmp_path):
        write_files(
            tmp_path,
            {
                ".gitignore": "generated/\n",
                "a.py": "",
                "generated/big.py": "",
                "untracked.py": "",
            },
        )
        git(tmp_path, "init", "-q")
        git(tmp_path, "add", "a.py", ".gitignore")
        assert self._names(tmp_path) == ["a.py", "untracked.py"]

    def test_symlink_leaving_the_tree_is_not_followed(self, tmp_path):
        outside = tmp_path / "outside"
        tree = tmp_path / "tree"
        write_files(outside, {"secrets.py": '"""PROD CREDENTIALS."""\n'})
        write_files(tree, {"a.py": "", "real.py": ""})
        (tree / "leak.py").symlink_to(outside / "secrets.py")
        (tree / "alias.py").symlink_to(tree / "real.py")
        assert self._names(tree) == ["a.py", "alias.py", "real.py"]

    def test_broken_files_do_not_abort_parse(self, tmp_path):
        write_files(tmp_path, {"ok.py": "def f(): pass\n", "bad.py": "def (:\n"})
        (tmp_path / "dangling.py").symlink_to(tmp_path / "missing.py")
        graph = parse_tree(tmp_path, pkg_root="p")
        assert "sym:ok.py::f" in graph["nodes"]
        assert "file:bad.py" in graph["nodes"]
        assert "file:dangling.py" not in graph["nodes"]


class TestSourceEncoding:
    def test_bom_and_declared_encoding_are_parsed(self, tmp_path):
        (tmp_path / "bom.py").write_bytes(b"\xef\xbb\xbfdef bom_func():\n    return 1\n")
        (tmp_path / "latin.py").write_bytes(
            b"# -*- coding: latin-1 -*-\ndef latin_func():\n    return 'caf\xe9'\n"
        )
        nodes = parse_tree(tmp_path, pkg_root="p")["nodes"]
        assert "sym:bom.py::bom_func" in nodes
        assert "sym:latin.py::latin_func" in nodes


class TestTypeScriptParsing:
    def _graph(self, tmp_path, files):
        write_files(tmp_path, files)
        return parse_tree(tmp_path, pkg_root="p")

    def test_symbols_imports_and_calls(self, tmp_path):
        graph = self._graph(
            tmp_path,
            {
                "lib/util.ts": (
                    "/** Shared helpers. */\nexport function format(s: string): string { return s.trim(); }\n"
                ),
                "app.ts": (
                    'import { format } from "./lib/util";\n'
                    "export function greet(name: string): string {\n"
                    "  return format(name);\n"
                    "}\n"
                    "export class Greeter {\n"
                    "  hello(): string { return this.prefix() + greet('x'); }\n"
                    "  prefix(): string { return '> '; }\n"
                    "}\n"
                    "export const shout = (s: string) => greet(s);\n"
                ),
            },
        )
        nodes = graph["nodes"]
        assert nodes["file:lib/util.ts"]["text"] == "Shared helpers."
        assert nodes["file:app.ts"]["lang"] == "typescript"
        greet = nodes["sym:app.ts::greet"]
        assert greet["line"] == 2
        assert greet["signature"] == "function greet(name: string): string"
        assert nodes["sym:app.ts::Greeter.hello"]["line"] == 6
        assert nodes["sym:app.ts::Greeter.prefix"]["line"] == 7
        assert "sym:app.ts::shout" in nodes
        assert ("file:app.ts", "file:lib/util.ts") in _edges(graph, "import")
        calls = _edges(graph, "call")
        assert ("sym:app.ts::greet", "sym:lib/util.ts::format") in calls
        assert ("sym:app.ts::Greeter.hello", "sym:app.ts::Greeter.prefix") in calls
        assert ("sym:app.ts::Greeter.hello", "sym:app.ts::greet") in calls
        assert ("sym:app.ts::shout", "sym:app.ts::greet") in calls

    def test_javascript_namespace_default_and_require_imports(self, tmp_path):
        graph = self._graph(
            tmp_path,
            {
                "a.js": "export function one() { return 1; }\nexport default function main() { return one(); }\n",
                "b.js": (
                    'import main, { one as uno } from "./a.js";\n'
                    'import * as ns from "./a.js";\n'
                    "const c = require('./a');\n"
                    "function run() { return main() + uno() + ns.one() + c.one(); }\n"
                ),
                "c.tsx": "export function Widget() { return <div />; }\n",
            },
        )
        nodes = graph["nodes"]
        assert "sym:c.tsx::Widget" in nodes
        calls = _edges(graph, "call")
        assert ("sym:b.js::run", "sym:a.js::main") in calls
        assert ("sym:b.js::run", "sym:a.js::one") in calls
        assert ("file:b.js", "file:a.js") in _edges(graph, "import")


class TestScriptModules:
    """How imports of real TypeScript projects find their files."""

    def _edges(self, tmp_path, files) -> tuple[set, set]:
        write_files(tmp_path, files)
        graph = parse_tree(tmp_path, pkg_root="p")
        strip = lambda pairs: {(a.split(":", 1)[1], b.split(":", 1)[1]) for a, b in pairs}  # noqa: E731
        return strip(_edges(graph, "import")), strip(_edges(graph, "call"))

    def test_tsconfig_paths_with_comments_and_extends(self, tmp_path):
        imports, calls = self._edges(
            tmp_path,
            {
                "tsconfig.base.json": (
                    '{\n  // shared\n  "compilerOptions": {"paths": {"@/*": ["./src/*"], "~cfg": ["./src/cfg.ts"],},},\n}'
                ),
                "web/tsconfig.json": '{"extends": "../tsconfig.base"}',
                "src/db.ts": "export function open() {}\n",
                "src/cfg.ts": "export const cfg = {};\n",
                "web/page.ts": 'import { open } from "@/db";\nimport { cfg } from "~cfg";\nexport function go() { open(); }\n',
            },
        )
        assert {("web/page.ts", "src/db.ts"), ("web/page.ts", "src/cfg.ts")} <= imports
        assert calls == {("web/page.ts::go", "src/db.ts::open")}

    def test_workspace_package_by_name(self, tmp_path):
        imports, _ = self._edges(
            tmp_path,
            {
                "packages/ui/package.json": '{"name": "@acme/ui", "main": "dist/index.js"}',
                "packages/ui/src/index.ts": 'export * from "./button";\n',
                "packages/ui/src/button.tsx": "export function Button() { return null; }\n",
                "apps/web/main.ts": 'import { Button } from "@acme/ui";\nimport "@acme/ui/button";\nimport React from "react";\n',
            },
        )
        assert ("apps/web/main.ts", "packages/ui/src/index.ts") in imports
        assert ("apps/web/main.ts", "packages/ui/src/button.tsx") in imports
        assert ("apps/web/main.ts", "packages/ui/src/button.tsx::Button") in imports  # through export *

    def test_import_never_escapes_the_tree(self, tmp_path):
        write_files(tmp_path, {"secret.ts": "export const s = 1;\n"})
        imports, _ = self._edges(tmp_path / "proj", {"a.ts": 'import { s } from "../secret";\n'})
        assert imports == set()

    def test_components_hooks_and_wrapped_functions(self, tmp_path):
        _, calls = self._edges(
            tmp_path,
            {
                "button.tsx": "export const Button = memo(() => <b />);\nexport default forwardRef(function (p, r) { return null; });\n",
                "page.tsx": (
                    'import { Button } from "./button";\nimport * as ui from "./button";\n'
                    "export function Page() { return <main><Button /><ui.Button>x</ui.Button></main>; }\n"
                ),
            },
        )
        assert calls == {("page.tsx::Page", "button.tsx::Button")}

    def test_receivers_typed_by_constructor_field_and_return(self, tmp_path):
        _, calls = self._edges(
            tmp_path,
            {
                "db.ts": "export class Db { run() {} }\nexport function connect(): Promise<Db> { return null!; }\n",
                "other.ts": "export class Other { run() {} }\n",
                "svc.ts": (
                    'import { Db, connect } from "./db";\nimport { Other } from "./other";\n'
                    "export class Svc {\n"
                    "  private extra: Other;\n"
                    "  constructor(private readonly db: Db) {}\n"
                    "  a = () => { this.db.run(); };\n"
                    "  b() { this.extra.run(); }\n"
                    "}\n"
                    "export async function c() { const db = await connect(); db.run(); }\n"
                ),
            },
        )
        assert {
            ("svc.ts::Svc.a", "db.ts::Db.run"),
            ("svc.ts::Svc.b", "other.ts::Other.run"),
            ("svc.ts::c", "db.ts::Db.run"),
        } <= calls
        assert ("svc.ts::Svc.a", "other.ts::Other.run") not in calls

    def test_destructured_require_and_renamed_exports(self, tmp_path):
        _, calls = self._edges(
            tmp_path,
            {
                "a.js": "function one() {}\nfunction two() {}\nexport { two as deux };\nexport { one };\n",
                "b.js": 'const { one: uno } = require("./a");\nimport { deux } from "./a";\nfunction go() { uno(); deux(); }\n',
            },
        )
        assert calls == {("b.js::go", "a.js::one"), ("b.js::go", "a.js::two")}

    def test_uses_without_a_call(self, tmp_path):
        files = {
            "m.ts": "export function cb() {}\nexport class Err {}\nexport class A { get size() { return 1 } }\n",
            "a.ts": (
                'import { cb, Err, A } from "./m";\nexport function g(xs: any[], a: A) {\n  xs.map(cb);\n'
                "  if (xs instanceof Err) return a.size;\n  return { cb };\n}\n"
            ),
        }
        assert _calls(tmp_path, files, "reference") == {
            ("sym:a.ts::g", "sym:m.ts::cb"),
            ("sym:a.ts::g", "sym:m.ts::Err"),
            ("sym:a.ts::g", "sym:m.ts::A.size"),
        }

    def test_builtin_methods_and_shadowed_names(self, tmp_path):
        files = {
            "ctx.ts": "export class Ctx { set(k: string) {} header(k: string) {} }\nexport function open() {}\n",
            "a.ts": (
                'import { Ctx, open } from "./ctx";\nconst seen = new Map();\n'
                "export function f(c: any, open: () => void) { seen.set(1); c.set(2); open(); c.header(3); }\n"
            ),
        }
        _, calls = self._edges(tmp_path, files)
        assert calls == set()
        assert _calls(tmp_path, files, "possible_call") == {("sym:a.ts::f", "sym:ctx.ts::Ctx.header")}


class TestDescriptions:
    @pytest.mark.parametrize(
        "doc,expected",
        [
            ("One line.", "One line."),
            ("First\nsentence here. Second one.", "First sentence here."),
            ("pkg.mod\n~~~~~~~\n\nWhat it does.\n\nMore.", "What it does."),
            ("Billing rules\n=============\n\nDetails.", "Billing rules"),
            ("Uses e.g. a cache, v1.2 only. Then more.", "Uses e.g. a cache, v1.2 only."),
            ("", ""),
        ],
    )
    def test_summary(self, doc, expected):
        assert summary(doc) == expected

    def _signatures(self, tmp_path, name, source):
        write_files(tmp_path, {name: source})
        nodes = parse_tree(tmp_path, pkg_root="p")["nodes"]
        return [n["signature"] for n in nodes.values() if n["kind"] == "sym"]

    def test_long_python_signature_keeps_names_and_drops_types(self, tmp_path):
        source = (
            "def short(a: int, *, b: str = 'x') -> bool: ...\n"
            "def long(first: dict[str, list[int]], /, second: dict[str, list[int]] = None, *rest: str,"
            " third: str = 'a rather long default', **extra: object) -> bool: ...\n"
        )
        assert self._signatures(tmp_path, "a.py", source) == [
            "def short(a: int, *, b: str='x') -> bool",
            "def long(first, /, second=None, *rest, third=…, **extra) -> bool",
        ]

    def test_script_signatures(self, tmp_path):
        source = (
            "export const f = async <T extends object>(a: T, b?: number): Promise<T> => a;\n"
            "export type Alias<T> = { a: T };\n"
            "export class Box<T> extends Base<T> { put({ a, b }: Record<string, unknown>, second: Map<string,"
            " Map<string, number>>, third?: ReadonlyArray<string>): void {} }\n"
        )
        assert self._signatures(tmp_path, "a.ts", source) == [
            "f(a: T, b?: number): Promise<T>",
            "type Alias",
            "class Box extends Base<T>",
            "put({…}, second, third?): void",
        ]


class TestPythonValues:
    def test_module_level_instance_is_followed_across_files(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "db.py": "class Pool:\n    def lease(self): pass\n\npool = Pool()\n",
                "other.py": "class Other:\n    def lease(self): pass\n",
                "app.py": "from db import pool\nfrom other import Other\ndef go():\n    pool.lease()\n",
            },
        )
        assert ("sym:app.py::go", "sym:db.py::Pool.lease") in calls
        assert ("sym:app.py::go", "sym:other.py::Other.lease") not in calls

    def test_return_annotation_types_the_receiver(self, tmp_path):
        calls = _calls(
            tmp_path,
            {
                "m.py": (
                    "class A:\n    def go(self): pass\nclass B:\n    def go(self): pass\n"
                    "def make() -> B: ...\ndef use():\n    x = make()\n    x.go()\n"
                )
            },
        )
        assert ("sym:m.py::use", "sym:m.py::B.go") in calls and (
            "sym:m.py::use",
            "sym:m.py::A.go",
        ) not in calls

    def test_module_level_call_belongs_to_the_file(self, tmp_path):
        files = {"a.py": "def setup(): pass\n", "run.py": "from a import setup\nif True:\n    setup()\n"}
        assert _calls(tmp_path, files) == {("file:run.py", "sym:a.py::setup")}

    def test_definitions_under_if_and_try_are_symbols(self, tmp_path):
        write_files(
            tmp_path,
            {
                "m.py": "try:\n    import x\nexcept ImportError:\n    def a(): pass\nelse:\n    def b(): pass\nif 1:\n    class C: pass\n"
            },
        )
        nodes = parse_tree(tmp_path, pkg_root="p")["nodes"]
        assert {"sym:m.py::a", "sym:m.py::b", "sym:m.py::C"} <= set(nodes)


class TestBulkCommits:
    def test_limit_counts_files_that_no_longer_exist(self, tmp_path):
        git(tmp_path, "init", "-q")
        write_files(tmp_path, {"seed.py": ""})
        commit_all(tmp_path, "initial")
        names = [f"m{i}.py" for i in range(12)]
        write_files(tmp_path, dict.fromkeys(names, "x = 1\n"))
        commit_all(tmp_path, "sweep")
        for name in names[2:]:
            (tmp_path / name).unlink()
        commit_all(tmp_path, "remove most")
        assert detect_co_edits(tmp_path, known_files={"m0.py", "m1.py"}).pairs == {}


class TestCoEditIncremental:
    def test_since_scans_only_new_commits(self, tmp_path):
        write_files(tmp_path, {"a.py": "", "b.py": "", "c.py": ""})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        write_files(tmp_path, {"a.py": "x = 1\n", "b.py": "y = 1\n"})
        commit_all(tmp_path, "a+b")
        first_head = git(tmp_path, "rev-parse", "HEAD").strip()
        assert detect_co_edits(tmp_path).pairs == {("a.py", "b.py"): 1}
        assert detect_co_edits(tmp_path, since=first_head).pairs == {}
        write_files(tmp_path, {"b.py": "y = 2\n", "c.py": "z = 1\n"})
        commit_all(tmp_path, "b+c")
        assert detect_co_edits(tmp_path, since=first_head).pairs == {("b.py", "c.py"): 1}
